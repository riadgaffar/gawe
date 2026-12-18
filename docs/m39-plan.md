# M39 build plan

Status: **Revision 4, approved by the owner on 2026-12-13.** The owner approved revision 3's
checkpoint structure and asked for four corrections, made here, with no further plan review.
See [Changes from revision 1](#changes-from-revision-1), [revision 2](#changes-from-revision-2)
and [revision 3](#changes-from-revision-3). It implements D1–D10 in
[m39-design.md](m39-design.md), revision 6. Revision 6 follows the owner's review of revision
5, which asked for no further full design review before planning. It also carries three
requirements from the owner's last D7 review (below). M39 changes `src/`, `migrations/`, `ui/`
and tests; `bench/` is unchanged. No paid model calls.

## Requirements from the owner's last D7 review

Settled as implementation requirements, with no new design decision:

1. **Approval decisions go through the cancel gate.**
   - A **human decision** takes the run's cancel gate shared and records the decision only if
     the run isn't terminal and no cancel is registered, checked and written while the gate is
     held. In Postgres its `UPDATE` also carries both conditions in its `WHERE`. A registered
     cancel or a terminal run refuses it with `run_finished`.
   - A **system closure** is trusted and separate. The approval store gets two methods:
     `record_decision` for people, with the conditions above, and `record_system_closure` for
     GAWE. The second requires only that the approval is still undecided, and sets
     `closed_by_system`. `close_for_run` and `close_stale_for_step` (which closes obsolete
     snapshots before a refreshed request) use only the second, so GAWE's own closures, after a
     cancel or while recovering a run that is already terminal, are never blocked by the
     conditions meant for people.
   - This closes the window between registration and the closing of approvals, so TA-V19's
     "can't be decided at any point after registration" holds.
2. **`finalized_at` follows the required bookkeeping only.** The completion hook is split.
   - **Required:** settling a governed proposal and settling an undo record. These run first,
     and an exception stops finishing: `finalized_at` stays unset and the sweep retries.
   - **Best-effort:** anchoring, which is logged and never blocks, as today.
   - `_notify_finished` keeps swallowing errors for anchoring only.
3. **A system closure's audit event is repaired, not lost.** `close_for_run` today decides first
   and audits second. Replaying it now also walks the run's approvals closed by the system
   (`closed_by_system`, migration 0018) and records any missing `approval.closed` event. That
   event is keyed by the approval id and recorded once. Finishing a run (D7) calls the replay,
   so a crash between the two writes is repaired by the sweep or by startup recovery.
   `record(once=True)` deduplicates on the whole payload's hash
   ([audit.py:226](../src/gawe/core/audit.py)), so a replay builds the payload from the
   **stored** approval (its original closure reason is its comment), never from the reason the
   current caller would give; a replay with a different reason would otherwise append a second
   event.

## Settled in planning

Routine details, checked against the code. None changes an approved decision.

- **Two migrations, not one.**
  - **0019** is the schema: approval order with the ambiguous-tie voiding, approval voiding,
    `executions.reached_target` and `.retryable`, `steps.authorization_generation`, the cancel
    request, `runs.finalized_at`, and their triggers and grants.
  - **0020** replaces `apply_people_change` with the proposer check and the fence arguments.
  - This lets the people behaviour land in S5 with the rest of D6, not in S1. The design's
    "0019" covers both.
- **The sweep is a new maintenance handler.** `MaintenanceRunner` dispatches by job kind, and a
  handler can also schedule work, as M33's people sweep does
  ([runner.py:112](../src/gawe/maintenance/runner.py)). The new kind, `run_finish`, schedules a
  job for every run that has either:
  - a registered cancel and isn't terminal, or
  - is terminal without `finalized_at`.

  Startup recovery adds terminal runs without `finalized_at` to what it resumes.
- **A run-only job shape.** `MaintenanceJob` today requires a plan version, step and action hash
  for every kind except tenant kinds ([maintenance.py:46](../src/gawe/core/maintenance.py)), and
  a run with a registered cancel may not be planned yet. So:
  - a new set, `RUN_KINDS` (just `run_finish`), takes `run_id` and nothing else from the run
    fields; the validator and `run_target` know it, and `run_target` is never called for it;
  - its identity is deterministic, one per run: `sha256` of `gawe.run_finish.v1`, the tenant and
    the run, which is also its operation key;
  - **scheduling it again reuses the job.** `created_at` and `deadline` are immutable
    ([maintenance.py:82](../src/gawe/core/maintenance.py)), so a job rebuilt with a new time
    would conflict with the stored one. The scheduler reads the job by id first and adds it only
    if it is absent, and builds it from stable times: `created_at` is the run's
    `cancel_requested_at`, else its `completed_at`, else its `created_at` (a historical terminal
    run may have neither); the deadline is a day after that. A rebuilt job is therefore identical to the stored one even when two
    schedulers race;
  - each tick, the handler first looks at the run. If the run is terminal and `finalized_at` is
    set, it writes the result `finished` and marks the job continued. Otherwise it submits the
    run to `advance` and moves the job one interval on, without a result. Submitting is
    asynchronous, so it never counts as completion; only a later tick that sees `finalized_at`
    does. Its outcomes, `finished` and `submitted`, join the runner's `OUTCOMES`;
  - its deadline is a day after creation and feeds only the overdue count and the heartbeat
    alarm; the job isn't given up at the deadline;
  - **it is exempt from the runner's deadline clamp.** When the runner releases an unresolved
    job it moves `due_at` to at most the deadline
    ([runner.py:285](../src/gawe/maintenance/runner.py)), so an overdue job becomes due on every
    tick and, with a small `max_jobs`, starves newer work. For `run_finish` the release always
    moves `due_at` one full retry interval on, whether the handler returned or failed.
- **Assembly already refuses a write without a read-back adapter**
  (`test_missing_readback_adapter_blocks_assembly`), so no new coverage test is needed.
- **Early proposer loss.** For the governed tools, the requester at dispatch is the proposer
  (`run.acting_user_id`), so D1 reports a requester's loss on a `people` or `settings` run as
  `proposer_lost`, the same code as the check at commit; `requester_lost` is for ordinary runs.
- **The cancel gate.**
  - Postgres: `pg_advisory_lock_shared` / `pg_advisory_lock` on a key derived from the run id,
    held on a dedicated connection for the length of the admission or registration.
  - In memory: a small reader-writer lock per run.
  - Both sit behind one `CancelGate` protocol, which the orchestrator, the executor's admissions
    and `ApiService.decide` share.
- **The fence for people changes.** `PeopleChangesStore.apply` opens the transaction, takes
  `people_lock_tenant` and the intent's row lock, reads the engine's clock and checks the fence,
  then calls `apply_people_change` in the same transaction. Settings `activate` does the same in
  Python.
- **Harness additions.** These are the only changes to M38's fixtures:
  - `stop.registered`, from a wrapper on the new registration method;
  - `stop.returned`, already recorded;
  - a crash hook at each new boundary, through the existing `Barrier.abort()`.
- **The frozen M38 block.** `results.py` keeps its M38 renderer for reference, but the test now
  checks the block in `results.md` against a fixed sha256. The M39 renderer is a new module,
  `tests/fixtures/temporal/comparison.py`, with its own markers.

**To confirm in S1, stopping to report if any fails:**
- the migration test can build a schema at 0018, insert pre-M39 rows (equal-timestamp approval
  requests, attempts, steps, terminal runs with and without an open approval), then upgrade it
  to 0019 inside the per-scenario schema fixture;
- `maintenance_jobs` has no database constraint that requires the run fields for a run-scoped
  kind; if it does, 0019 relaxes it for `run_finish` only.

## Working rules and verification

Work on a new branch `authority-lifetime` from `main` (M38 merged, plus the decided record, this
design and this plan, once committed). Don't commit, stage or push; the owner reviews and
commits each checkpoint.

**Database safety.** Migrations 0019 and 0020 run only in throwaway schemas:
- the contract suite's per-module and per-scenario schemas;
- the migration test's own schema;
- `make test-schema`'s database.

Before any Alembic or psql command, `gawe.db.session.database_url()` is asserted to name that
target. The dev database's Alembic version is recorded before S1 and after every step, and must
stay at `0018`; it moves only if the owner asks.

Run S1–S8 in order, and stop for the owner's review after each with:
- the diff summary;
- the verification output, with logs in an ignored `bench-results/m39-sN-*.txt`;
- known limits;
- a suggested one-line commit message.

At each checkpoint run:
- `make check` (in the background) and `make check-docs`;
- `make test-integration`, which runs the Postgres contract and scenario tests;
- every benchmark group, with records identical, field by field, to M38's runs
  (`20261213T190618Z-scripted`, `…190620Z-integrity`, `…190620Z-undo-integrity`,
  `…190622Z-record-changes`, `…190624Z-replay`, `…190624Z-demo`, `…190626Z-effects`).
  Generation-0 identities and refusal-only auditing are what keep them identical. A difference
  is a finding, reported before going on.

`make test-schema` runs in S1, S5 and S8. `make ui-check` runs in S8.

**Changed M38 outcomes by checkpoint:**

| Checkpoint | Rows matching the decision |
|---|---|
| S1–S3 | 0 of 15 |
| S4 | 13 of 15 |
| S5 | 13 of 15 (adds the transactional guarantees) |
| S6 | 15 of 15 |
| S7–S8 | 15 of 15 |

**When a scenario disagrees with the design:** it isn't pinned to what it does. The evidence
goes under `bench-results/m39-evidence/`, the cause is found, and a code fault is fixed. If
fixing it would change approved semantics, the step stops for an owner decision. If
verification fails twice on the same step, stop and report.

## S1. Freeze M38, migration 0019, stores (D8, schema)

- **Freeze M38 (D8).**
  - Copy M38's observations, dispositions and test names into
    `tests/fixtures/temporal/m38_frozen.py`.
  - Change `test_temporal_results.py` to check the M38 block in `results.md` against a fixed
    sha256.
  - The block's text doesn't change.
- **Migration 0019** (`migrations/sql/0019_authority_lifetime.sql` and its Alembic wrapper):
  - `approvals.request_seq`, with its unique index, immutability trigger and backfill. Ties on
    waiting steps are ordered by decision, then voided `ambiguous_order` as D3's table says.
  - `approvals.voided_at` and `.void_reason`, with the set-once trigger.
  - `executions.reached_target` and `.retryable`.
  - `steps.authorization_generation`.
  - `runs.cancel_requested_at` and `.cancel_requested_by`, and `runs.finalized_at`. Runs
    already terminal get `finalized_at = completed_at` (or the migration's time if that is
    missing), **unless** their bookkeeping may be unfinished. A terminal run stays unfinalized
    if it has:
    - an open approval;
    - a governed proposal still `proposed` (a settings version or a people change whose run is
      this run), which a crash between closing approvals and the completion hook leaves behind;
    - for an undo run, the original step's undo record still `requested`;
    - an approval closed by the system (`closed_by_system`) with no `approval.closed` event in
      the run's audit chain, which a crash just after the closure leaves behind.

    The first sweep finishes only those, never the whole history; the migration test counts
    them.
  - Any constraint `run_finish` needs on `maintenance_jobs` (above).
  - Grants for `gawe_app`.
- **Stores** (Postgres and in-memory) read and write the new columns. Nothing in the engine uses
  them yet: every new value is its default, so behaviour doesn't change.
- **Tests:**
  - the migration test's **schema half**: each tie in D3's table, with both UUID orders, on
    finished and waiting steps, numbered and voided as the table says; `request_seq` immutable
    afterwards; the `finalized_at` backfill, with each of the four unfinished cases above left
    unset. Two fixtures are exactly the reproduced cases: a cancelled run with `completed_at`
    set, no open approval and its settings proposal still `proposed`; and a cancelled run with
    `completed_at` set, no open approval, an approval rejected by `gawe.system` and no
    `approval.closed` event. A third has two system closures in one cancelled run and only one
    of their events: the check is **per approval**, comparing each closure's canonical payload
    hash with the run's audit chain, so a run-level "has an `approval.closed`" check can't
    pass it. The half that drives authorization and recovery after the migration needs S4, and
    runs there;
  - the store round-trips;
  - `make test-schema` with new checks for the triggers, the index and the grants.

Suggested commit: `feat(db): migration 0019 for authority lifetime; freeze M38's results`

## S2. Approval order and voiding (D3)

- `latest_request`, `step_decision`, `state_for`, the trace and the run page's history all order
  by `request_seq`.
- `require_approved` accepts only the latest request for the action hash, if it is approved, not
  voided and unexpired (or resuming).
- `ApprovalService.void(approval_id, reason)`: set-once, only on an approved approval, audited
  `approval.voided`.
- `state_for` reports `voided`.
- Request insertion assigns `request_seq`, retrying once on a race for the same number.
- **Tests:**
  - unit tests: `require_approved` against `state_for`; the voiding rules;
  - TA-V2 (distinct and equal timestamps).
- **Expected:** no M38 row changes. TA-V2's equal-timestamp case is new.

Suggested commit: `fix(approvals): only the latest request authorizes; a durable request order and voiding`

## S3. Attempts, ownership and one operation identity (D2, D5)

- **Recording attempts.**
  - `reached_target` and `retryable` are written by every path that closes an attempt:
    `_run_attempts`, `_execute_write`, `_take_over_if_stale` and the resolver's `_apply`.
  - A permanent pre-dispatch failure writes the intent's result before it closes the attempt.
- **Ownership.**
  - Every write that settles an intent is conditional on its `lease_owner` and revision.
  - A lease conflict, a revision conflict or a lost fence raises `ConcurrentExecutionError`
    without writing anything.
- **Re-admission, two cases.** For an intent with no result and no refusal evidence:
  - **no attempt at all** (the worker crashed after creating the intent): nothing was started,
    so it is re-admitted through D1. No retry condition applies, since nothing has been tried;
  - **attempts, every one `reached_target = false`, the last `retryable`**: re-admitted the
    same way;
  - **anything else** (an attempt that may have reached the target, or a permanent failure)
    reconciles only, as today.

  Recorded refusal evidence always settles the intent instead. A re-admission goes through D1
  (a no-op check until S4), the retry budget, the approval's expiry, the deadline and, from S6,
  the cancel gate.
- **Handing a re-admissible intent back to the driver.** The read-back handler has no executor
  ([readback.py:3](../src/gawe/maintenance/readback.py)), and neither has the orchestrator's
  `_reconcile_pending`. So:
  - `VerificationResolver.resolve` checks the two re-admissible cases **before** reading the
    target, and returns a new status, `readmit`, instead of reading;
  - the read-back handler, holding the job's lease, **releases** it in one write: owner and
    expiry cleared, revision bumped, no result, and `due_at` moved one interval on, so the job
    isn't immediately eligible again. It counts the outcome `readmitted`, which joins the
    runner's `OUTCOMES` ([runner.py:45](../src/gawe/maintenance/runner.py)), and calls
    `continue_run`;
  - `_reconcile_pending` sends a re-admissible intent's step to the executor's re-admission
    path, not `reconcile`.
- **An explicit re-admission path in the executor.** Two things today stand in the way:
  `execute` reconciles any existing intent ([executor.py:172](../src/gawe/core/executor.py)),
  and the ordinary takeover of an `executing` step waits for the step's 5-minute lease
  ([:515](../src/gawe/core/executor.py)). The intent's lease is 30 seconds and its verification
  window 5 minutes, so the ordinary takeover would come only at the deadline. So
  `Executor.readmit(step)`:
  - takes the **intent's** lease: a compare-and-set that succeeds only if the intent has no
    owner or its lease has expired;
  - **first**, under that ownership, revalidates everything D2 requires: no result, not
    continued, no refusal evidence, the attempt history still proving nothing was sent, the
    retry budget, the approval's expiry, the deadline, the step `executing` at this generation
    and action hash, the run running, and (from S6) the cancel gate. Only once the history is
    confirmed under the lease may any check below settle the intent;
  - **then** runs **every fresh-dispatch check** `execute` runs before a write, shared through
    one function rather than copied: the action hash recomputed (`stored_hash_drift`),
    prepare-only (M20, so a deployment that now reserves the tool for a person refuses it), the
    manifest loaded and not retired, the tool implemented, and the arguments valid against the
    input schema. A failure settles the intent `not_dispatched` with that code, which is safe
    because the history was just confirmed;
  - **hash drift reaches a terminal state without weakening identity checks.** With
    `stored_hash_drift`, the step's stored arguments no longer produce its action hash, so the
    resolver's `_validate_identity` ([verification.py:405](../src/gawe/core/verification.py))
    rightly refuses to reconcile it, and the intent would stay uncontinued. That refusal
    therefore doesn't go through `resolve`: the owner records the intent's result, fails the step
    `stored_hash_drift` by a transition that expects the step's **stored** action hash (not a
    recomputed one), and marks the intent continued, matching it by its own stored identity.
    `_validate_identity` is unchanged; a regression test drives a drifted step to a failed step
    and a continued intent, and checks that reconciliation still refuses the drifted identity;
  - bypasses `_take_over_if_stale`, the step-level takeover: the intent's lease is the
    ownership that counts for a write with an intent;
  - then dispatches as `_execute_write` does, starting from the next attempt number.

  `execute` calls `readmit` when it finds a re-admissible intent, and reconciles any other.
- **One operation identity.** `operation_identity(action_hash, plan_version, generation)` is used
  by the executor's legacy check, verification (`prepare`, `find`, `acknowledge`), undo
  (`undo_identity`, `UndoService.request`'s lookup, `reversal_key` for restores), grant expiry
  and the trace. Generation 0 gives today's values; a unit test asserts this for all five
  components.
- **Recovering the audit.** An earlier generation's intent with a result and no `evidence_seq`
  gets its audit event recorded once, then is marked continued.
- **Tests:**
  - TA-V14 (four failure kinds; the limits on re-admission; re-admission without the lease
    changes nothing);
  - re-admission 31 seconds after a crash during a retryable failure, once driven directly
    (`advance`) and once by the maintenance tick, each sending exactly once, well before the
    verification deadline;
  - TA-V14's deployment-change case: a crash just after the intent is created, a restart with
    the tool now prepare-only, then 31 seconds, through both recovery paths. Nothing is sent and
    the intent settles `prepare_only`. (The existing
    [test_prepare_only.py:180](../tests/unit/test_prepare_only.py) waits six minutes, past the
    deadline, so it can't catch this.) The same for a retired manifest;
  - the read-back handler's release: the job isn't picked up again in the same interval, and a
    delayed `continue_run` (the background pool) still ends in one send;
  - unit tests for each closing path's `reached_target` and `retryable`, and for owner-only
    settlement.
- **Expected:** no M38 row changes; benchmarks identical. One existing test changes: the
  `intent` boundary of [test_write_readback.py:417](../tests/unit/test_write_readback.py)
  expects `waiting_verification`, then `unknown`. Under D2 the intent is re-admitted and sent
  once, so it expects `completed` and exactly one call after the crash. The `attempt` boundary
  keeps today's outcome.

Suggested commit: `feat(executor): recorded non-dispatch proof, owner-only settlement and one operation identity`

## S4. The authority check and asking again (D1, D4, D5)

- **The check.** `AuthorityCheck`, with its OIDC and token-mode readers, runs in `_execute_write`
  before each attempt. Precedence: `requester_lost`, then `authority_unreadable`, then
  `approver_lost`. Only refusals are audited (`authority.refused`).
- **Asking again.**
  - `approver_lost` voids the approval and moves the step back to READY with
    `authority_reapproval`. The generation goes up by one in the same transition, after the
    intent's result.
  - The step is prepared again with `reapproval=False` and decided again under the current
    rules.
  - `engine.reapproval_floor` is added in the policy engine.
  - For `gawe.people.apply`, `approver_lost` is `approval_void`, terminal.
- **Ending the run.** `requester_lost` and `authority_unreadable` end it: the rest of the steps
  fail with the same code, open approvals are closed (approvals first, then the terminal status,
  as D7 orders it), and sent steps keep reconciling.
- **Pins.** The pins change for TA-R1, R2, R3, R4, A3, A4, A8, T3, T4 and I2, and for TA-A7,
  P1 and P2: they remove authority before the step is claimed, so S4's dispatch check already
  decides them (`approver_lost` and asking again for A7; `proposer_lost` for P1 and P2).
- **The migration test's second half.** Over a database migrated from 0018 with tied approvals,
  including a step with an unresolved write intent: recovery never sends under a tied approval;
  a voided `ambiguous_order` approval asks again; the step's history shows the order.
- **Tests:**
  - TA-V1, V3, V4, V5, V6 (email, reversible CRM write with undo, IT grant through expiry,
    generation 2, with a crash at each D3 boundary) and V7;
  - TA-V16's first half (the restore's approval invalidated);
  - unit tests for the precedence table and the floor.
- **Expected:** 13 of the 15 rows now match the decision.

Suggested commit: `feat(engine): re-read the requester and approver before every write; ask again when the approver is lost`

## S5. Governed changes (D6)

- **Migration 0020.**
  - Drops `apply_people_change(uuid)` and creates `apply_people_change(uuid, fence...)`, with
    the fence arguments defaulting to null. A call with only the change id still resolves, and
    applies **only immediate changes**: a run-backed change called without a fence is refused
    `fence_required`.
  - Adds the proposer check for run-backed changes.
  - Re-issues the grants 0017 gave (`REVOKE ALL ... FROM PUBLIC`, `GRANT EXECUTE ... TO
    gawe_app`) on the new signature; `make test-schema` checks them and that the old signature
    is gone.
- **Existing callers.**
  - [tests/sql/test_people_changes.sql](../tests/sql/test_people_changes.sql) and
    [test_people_changes_postgres.py](../tests/contract/test_people_changes_postgres.py): the
    immediate cases keep calling with the id alone; the governed cases get real fenced intents
    from a small fixture that creates the run's write intent and holds its lease.
  - `PeopleChangesStore.apply` calls the new signature (below); `apply_now` keeps the id-only
    call.
  - Settings: `SettingsVersionStore.activate` requires the fence. Its direct tests
    ([test_settings_store.py:70](../tests/contract/test_settings_store.py) and the rest of that
    module) get fenced intents from the same fixture, as does the helper in
    [test_settings_runs.py:50](../tests/unit/test_settings_runs.py), which calls `activate`
    directly.
- **Applying under the fence.**
  - `PeopleChangesStore.apply` and `SettingsVersionStore.activate` take the tenant lock and the
    intent's row lock, read the clock, check the fence, then apply.
  - Settings also checks the proposer and the approver of the latest request.
  - Their codes are `proposer_lost`, `approver_lost`, `approval_void` and `dispatch_fenced`.
    The first three join `REFUSAL_CODES`, and the resolver maps `approver_lost` to "ask again".
    `dispatch_fenced` is handled as an ownership conflict.
- **Governed read-backs** take the intent over, then read under the tenant lock. A change still
  `proposed` gives `not_applied`, written as immutable evidence, with a `MaintenanceJob`
  invariant like refusal proof. Then the checks run, and the result is written once.
- **Tests:**
  - TA-V8;
  - TA-V9, including the crash after the evidence;
  - TA-V10;
  - TA-V15 (stalled with a takeover, the reverse order, expired with no takeover, immediate
    changes unaffected);
  - `make test-schema`.
- **Expected:** still 13 of 15. TA-A7, P1 and P2 were decided at dispatch in S4; S5 adds the
  check at commit, which TA-V8, V9, V10 and V15 prove.

Suggested commit: `feat(governed): check the proposer and approver when a change is applied, fenced against stale workers`

## S6. The cancel gate (D7: registration, admission, terminal transitions)

- **The `CancelGate`** and `Orchestrator.register_cancel`, which commits
  `cancel_requested_at` under the exclusive gate.
- **Admissions** take the gate shared: starting a step, requesting an approval (D4's fresh
  request included), and every attempt in `_execute_write` and `_run_attempts`, read retries
  included.
- **Approval decisions** take the gate shared, with the conditional `UPDATE` (requirement 1).
- **Terminal transitions** take the gate shared; a registered cancel ends the run `cancelled`.
- **The release** runs on every return of an `advance` that acquired the run lock, and on none
  that didn't. `cancel` registers, then tries the run lock without waiting, and returns
  `cancelled` or `pending`.
- **The response:** the `cancel` block, with the per-step state table D7 describes. The plan's
  full mapping is in the module's docstring and its unit test.
- **Harness.**
  - `stop.registered`, from a wrapper on `register_cancel`.
  - `SentCancel` keeps the response's `cancel` block, not only the HTTP and run status
    ([cancel.py:66](../tests/fixtures/temporal/cancel.py)). TA-C3 and V17 wait on
    `stop.returned`.
  - An `admitted` causal entry from a wrapper on the gate's shared side, naming what was admitted
    (step, approval request, attempt). It is recorded **after** the admission's write commits and
    **before** the gate is released; `stop.registered` likewise after the registration commits
    and before the exclusive gate is released. Since the gate orders the two, the causal
    record's numbering then keeps their real order.
  - The oracle's stop checks gain one assertion, against `stop.registered`: no `admitted` entry
    after it. M38's assertion against `stop.committed` stays.
- **Pins.** The pins change for TA-C3 and C4.
- **Tests:**
  - TA-V11, V17, V18;
  - the **live** half of the existing `test_cancel_refuses_while_a_step_is_executing`: within
    the lease, the cancel is registered and `pending`. Its abandoned half moves to S7, where the
    takeover is built.
- **Expected:** 15 of 15 rows match.

Suggested commit: `feat(cancel): a stop ends a run at the next admission, ordered by a gate`

## S7. Finishing a run (D7: finalization, sweep, abandoned steps, undo)

- **Order.** Approvals are closed before the terminal status. Deciding an approval of a terminal
  run is refused (`run_finished`); with S6 this holds from registration on.
- **The completion hook** is split into required and best-effort parts, and `finalized_at` is
  set after the required part (requirement 2).
- **`close_for_run`** repairs missing `approval.closed` events (requirement 3).
- **Sweeping.** The `run_finish` maintenance handler is added, and startup recovery picks up
  terminal runs without `finalized_at`.
- **A step left executing.** Live or abandoned is decided by the lease rule, and an abandoned
  step is taken over by finishing. The abandoned half of
  `test_cancel_refuses_while_a_step_is_executing` lands here: past the lease, the cancel finishes
  and the run is `cancelled`.
- **Undo.** `UndoRuns.finished` defers while the restore's intent has no result. The read-back
  that settles the restore settles the undo record and records `step.undone` or
  `step.undo_failed` once.
- **Tests:**
  - TA-V12, V13;
  - TA-V16's second half (a cancel during read-back, a late agreement, an unknown);
  - TA-V19 (live and abandoned; a crash at each finishing boundary, including between a closure
    and its audit event, and a failing required hook).
- **Expected:** no pin changes. Every **terminal** run in the scenario and benchmark suites ends
  with `finalized_at` set. Runs left paused on purpose (TA-A1, A2, and the paused records in the
  demo and replay baselines) stay unfinalized.
- **Repeated scheduling.** The `run_finish` scheduler runs twice, and two schedulers race, for
  the same run: one job, unchanged; a delayed asynchronous `advance` still ends with the job
  `finished` only after `finalized_at` is seen. A terminal run with neither timestamp schedules
  from `created_at`. An overdue `run_finish` job, with `max_jobs=1` and a failing handler,
  doesn't take consecutive ticks from newer work.
- **Closure replay.** A replay after the closure's audit was lost records exactly one
  `approval.closed`, with the original reason, even when the caller replaying it names
  another.
- **System closures through Postgres.** Tests through the Postgres approval store: a human
  decision refused after registration and after the end; `record_system_closure` succeeding on
  a cancelled run and on a run already terminal during recovery.

Suggested commit: `feat(engine): a run is finished only when its bookkeeping is; the sweep finishes the rest`

## S8. UI, trace, comparison and docs (D8, D10)

- **UI:**
  - a voided approval and its reason in the step's history, with the step shown as asking
    again;
  - the cancel's per-step states on the run page.
- **Trace:** each generation's keys, with an earlier generation's intent shown as superseded.
- **The comparison:** `comparison.py` renders the M38/M39 block into `results.md`, with a sync
  test.
- **Docs:**
  - `results.md`'s M39 section, with a hand-written lead and the generated comparison;
  - the threat model's new rows, with T73 and T74 repointed;
  - the record's "How M39 uses this", marked done;
  - the roadmap's M39 row;
  - the design's status.
- **Verification:** `make test-schema`, `make ui-check` and the full checkpoint run.

Suggested commit: `docs: M39 results, threat model and the M38/M39 comparison; UI for voided approvals and cancels`

## Expected size

Roughly 60–80 new tests:
- 19 new scenarios (TA-V1–V19), several of them parametrized;
- 15 changed pins;
- the migration test;
- unit tests for the precedence table, the floor, identities, attempt closing, ownership, the
  gate and the cancel state mapping.

The existing tests change as design section 7 lists.

## Progress

- Phase 2: design revisions 1–6, reviewed by the owner on 2026-12-13; revision 6 follows the last
  review, which asked for no further full design review.
- Phase 3: this plan, drafted 2026-12-13, with the owner's three D7 requirements; revision 4
  approved 2026-12-13.
- S1 (2026-12-13): M38's block frozen (`m38_frozen.py`, sha256 checked; `results.write()`
  refuses); migration 0019 (SQL, with its own transaction under psql, and the Alembic wrapper's
  `finalized_at` backfill); the stores read and write the new columns, the store numbering every
  request; `tests/sql/test_authority_lifetime.sql`; the migration test's schema half; store
  round-trips. Confirmed: the migration test builds a schema at 0018 and upgrades it in a
  throwaway schema, and `maintenance_jobs` needs no change for `run_finish`. Found while
  testing: a waiting step's one current-hash request tied in time with an older-hash request was
  ordered by id; 0019 now orders requests for the current action last within any tie, so the
  current one is always the latest.
- S2 (2026-12-13): both stores order a step's requests by `request_seq`; `latest_request`
  (and through it `step_decision`, `state_for`, the trace and the run page) uses that order;
  `require_approved` accepts only the latest request for the action, approved, not voided and
  unexpired (expiry ignored only when resuming); `ApprovalService.void`, set once and idempotent
  for the same reason, audited `approval.voided` once; `state_for` reports `voided`;
  `latest_approved` (M24's earlier calls) skips voided approvals. TA-V2 runs through the
  executor's dispatch check in `tests/unit/test_approval_order.py`. Not yet: the orchestrator
  treats a `voided` state as a missing approval until S4's asking again; the settings
  activation's approver (`settings_runs._approver`) still picks the latest approval by time, and
  S5's governed checks replace it.
- S3 (2026-12-13): every closing path records `reached_target` and `retryable`; a permanent
  pre-dispatch failure is settled before its attempt closes; every settling write by the
  executor is conditional on the revision it holds (`_settle`). Re-admission:
  `VerificationResolver.readmissible`, `resolve` returning `readmit`, the read-back handler's
  release (`readmitted`), and `Executor.readmit`, which shares the dispatch loop
  (`_dispatch`) and the fresh-dispatch checks (`_dispatch_refusal`) with `execute`.
  `operation_identity`, `undo_identity`, `reversal_key`, grant expiry, the read-back payload and
  the trace carry the generation, unchanged at 0; `acknowledge` finishes an earlier
  generation's intent. Tests in `tests/unit/test_readmission.py`. Settled while building:
  - **Check order in `readmit`.** Drift comes right after the history is confirmed and before
    the budget, deadline and approval checks: those settle through `resolve`, which refuses a
    drifted identity, so a drifted intent would otherwise be settled and then stuck.
  - **`resolve` hands back an unowned, unsent intent before validating identity.** It reads
    and writes nothing then, and `readmit` checks everything under the intent's lease. Without
    this, a drifted step fell through to `execute`'s ordinary refusal and its intent was never
    settled. `_validate_identity` is unchanged.
  - **The deadline.** An intent proven unsent that reaches its deadline settles
    `not_dispatched` / `dispatch_deadline`, not `unknown`: by `readmit`, or by `resolve` when the
    dispatcher itself reaches it.
  - **A run or step that has moved on** (not running, not executing, another action or
    generation) isn't re-admissible; its intent is read back as before. S6's cancel gate covers
    cancellation.
  - **Two existing tests change.** The `intent` crash boundary now completes with one send (as
    planned; rewritten in the same lines, since M38's frozen block cites this file by line).
    And `test_stale_dispatcher_cannot_write_after_takeover_and_cancellation[retry]`: the
    dispatcher's 30-second intent lease expires during its retry backoff, so the takeover
    re-admits and sends once; the stale dispatcher is fenced by `renew_dispatch` and sends
    nothing. A worker asleep past its lease is indistinguishable from a crashed one.
- S4 (2026-12-15): `AuthorityCheck` (`core/authority.py`) re-reads the requester and the
  approver in `_dispatch` after the approval check, before each attempt; readers are
  `PostgresAuthority` (`db/authority_store.py`, OIDC on Postgres) and `TokenAuthority` (token
  mode). A refusal settles the intent `not_dispatched` with its code and is audited
  `authority.refused`. `approver_lost` goes back to READY through the resolver: the approval
  voided (`ApprovalService.void_authorizing`), `authority_reapproval` set to its role, the
  decision cleared and the generation raised, in the transition. Preparation and policy run
  again; the engine's `engine.reapproval_floor` turns an `allow` into a human approval from that
  role, and the orchestrator asks again for a `voided` state. A run-ending code closes the run's
  approvals, fails its unfinished steps with that code and fails the run. Moved M38's 13 rows
  (`test_temporal_authority.py`, `pins.py`); new tests in `tests/unit/test_authority_check.py`
  (precedence, the floor, TA-V3–V7 and V16's first half, V6 through each crash stage) and
  `tests/contract/test_m39_authority.py` (TA-V1, V7's rules half, recovery after 0019 over tied
  approvals). Settled while building:
  - **0019 treats a claimed step's tie as ambiguous too.** S1 limited "current" to steps not yet
    dispatched. A claimed step's intent is re-admitted when proven unsent (S3), and a tie
    mustn't authorize that send, so 0019 now counts every unfinished status, as D3 says ("the
    step isn't finished"). A read-back needs no approval, so voiding never blocks one. New
    migration test for executing, verifying and awaiting read-back.
  - **A crash between the void's store write and its audit is finished on recovery.**
    `void_authorizing` calls `void` again when the approval is already voided for the same
    reason, so `approval.voided` is recorded exactly once.
  - **TA-V6's grant** uses an admin-level grant (the baseline grant needs no approval). Through
    the expiry, the sent generation's grant is revoked; the refused generation's expiry job
    finds nothing granted under its key and records `not_granted`, as for any grant never sent.
- S5 (2026-12-15): migration 0020 replaces `apply_people_change(uuid)` with
  `apply_people_change(uuid, fence_job, fence_owner, fence_generation, fence_now)`: a run-backed
  change checks its intent's fence (`fence_required`, `dispatch_fenced`) and its proposer
  (`proposer_lost`), and reads the latest request by `request_seq`, refusing a voided one
  (`approval_void`); grants re-issued, the old signature gone. `core/governed.py` holds the
  fence (`Fence`, `fence_holds`) and the codes. `ToolCall.fence` carries the intent;
  `dispatch_fenced` raises `ConcurrentExecutionError` and records nothing.
  `PostgresPeopleChanges.apply` takes the tenant lock, the intent's row lock
  (`maintenance_store.lock_job`), then the time; `apply_immediate` keeps the id-only call.
  `SettingsVersionStore.activate` takes the fence, a clock and `authorize` (the settings tool's
  `_authorize`: the latest request, approved and not voided, and `AuthorityCheck` on both
  people), under the tenant lock and the intent's lock, in memory and on Postgres; it names the
  approver, replacing `settings_runs._approver`. The governed codes joined `REFUSAL_CODES`; the
  resolver's refusal path follows `result_target`, so `approver_lost` asks again. Governed
  read-backs read under the tenant lock; a change still proposed gives `not_applied` evidence
  (immutable, a `MaintenanceJob` invariant), then `governed_check` and the result once
  (`_finish_not_applied`). Tests: `tests/contract/test_m39_governed.py` (TA-V8, V9 with both
  crashes, V10 both orders, V15's three cases and immediate changes), the SQL checks in
  `tests/sql/test_people_changes.sql`, `tests/contract/test_migration_0020.py` (the wrapper,
  down and up), and `tests/fixtures/fenced.py` for direct callers. Settled while building:
  - **The fence comes after the state check** in `apply_people_change`, so 0017's codes for a
    change that isn't proposed stay as they were. A fenced worker records nothing either way:
    every settle is conditional on owning the intent.
  - **One SQL case changed.** "An approval decided by the proposer" had a security_admin
    propose, which the API can't do; with the proposer check it got `proposer_lost` first. The
    admin now proposes and approves their own change; a new case checks that `proposer_lost`
    comes before any check of the approval.
  - **A governed change is read even past its deadline.** Recovery would otherwise mark it
    `unknown` without reading; the read under GAWE's own lock still proves `not_applied`
    (TA-V15's case with no takeover).
  - **The read-back's checks use D1's `AuthorityCheck`.** For a people change, an approver who
    lost and regained `security_admin` (a new revision) reads as holding there, so the result
    is `governed_not_applied` rather than `approval_void`; both are terminal.
- S6 (2026-12-15): the cancel gate (`core/cancel.py`: `CancelGate`, `InMemoryCancelGate`;
  `db/cancel_gate.py`: `PostgresCancelGate`, a session advisory lock on its own connection),
  one per wiring in `Stores.gate`, shared by the orchestrator, the executor and the approval
  service. `Orchestrator.cancel` registers under the gate exclusively (`register_cancel`,
  audited `run.cancel_requested` once), then tries the run lock without waiting and returns
  `cancelled`, `pending` or `already_finished`. `admit` starts a step, requests an approval
  (D4's fresh request included) and starts every attempt of both executor loops only if no
  cancel is registered. `_finish` is the one terminal transition, under the gate: a registered
  cancel ends the run `cancelled`. Every return of an `advance` that took the run lock goes
  through `_release`; a crash releases the lock and nothing else. Approval stores split
  `record_decision` (people: refused `RunFinishedError` once the run has ended or has a cancel,
  in the `UPDATE`'s `WHERE` on Postgres; 409 `run_finished` from the API, audited
  `approval.refused`) from `record_system_closure` (GAWE: needs only an undecided approval),
  which `close_for_run` and `close_stale_for_step` use. The run view and the cancel's response
  carry the `cancel` block (`step_state`, its table in the module docstring). Harness:
  `stop.registered`, `admitted`, `SentCancel.cancel`, and the oracle's check that nothing is
  admitted after registration. Moved TA-C3 and C4 (`pins.py`). Tests:
  `tests/unit/test_m39_cancel.py` (the gate, the state table, TA-V11, V17, V18, decisions
  after registration), `tests/contract/test_m39_cancel_store.py` (both decision methods on both
  stores, the gate on Postgres), and the live half of the old executing-step cancel test.
  Settled while building:
  - **The in-memory gate queues a new shared holder behind a waiting exclusive one**, as
    Postgres's lock queue does. Without it, TA-V18's attempt race let the pass re-enter the gate
    and complete the run before the waiting registration, which then found it finished.
  - **The gate refuses re-entry** (`GateReentryError`) in both implementations, since a nested
    shared acquire on Postgres can wait behind a registration that waits on it. It found one
    test that took over and cancelled from inside the dispatcher's own attempt admission, in
    one thread: `test_stale_dispatcher_cannot_write_after_takeover_and_cancellation[attempt]`
    now lands the takeover just after the admission, before the next renewal, the same moment
    outside the gate (after the lines M38's block cites).
  - **A refused attempt.** A write's intent settles `not_dispatched` / `cancelled` and the
    resolver fails the step; a read fails `cancelled`. A step is admitted once it has an
    attempt, so a write refused before its first attempt reports `stopped`, not `not_sent`.
  - **Endings keep their order.** `_finish` fails the remaining steps under the gate (it
    replaces `_terminate_remaining`); closing approvals before the run turns terminal, for
    every ending, is S7's.
  - **Two harness tests changed** (`test_temporal_barriers.py`): the full-run sequence now
    includes the three admissions, and the handshake test checks that the cancel registers and
    returns `pending` while the pass holds the lock. The `admitted` entry names its kind in a
    field called `admitted`, since `kind` is the record's own argument.
- S7 (2026-12-17): every ending closes the run's approvals before the terminal status
  (`_terminal`, `_finish_cancel`), then `_finalize` runs the required bookkeeping
  (`settle_finished` in the wiring: the undo record, the settings proposal, the people change)
  and sets `finalized_at` last; anchoring (`on_finished`) follows the mark, best-effort. A
  required part that raises or defers (returns False) leaves the mark unset, and the next
  `advance` on a terminal run finishes it. `close_for_run` replays any system closure's missing
  `approval.closed` event, once per approval, from the stored approval. `run_finish`
  (`maintenance/run_finish.py`, kind set `RUN_KINDS`): one job per run by a fixed id, added only
  if absent, from `runs.unfinished()` (a registered cancel on a live run, or a terminal run
  without the mark; both stores); a tick finds the mark (`finished`) or submits the run
  (`submitted`), and the runner moves it a full interval, never clamped to its deadline. Startup
  recovery also drives terminal runs without the mark. A cancel that finds a step executing with
  nobody holding the run lock goes through the executor's lease rule (`_take_over_abandoned`):
  within the lease it backs off (`pending`); past it the open attempt closes `lease_expired`
  and the refused next attempt fails the step `cancelled`, or a write's intent reconciles.
  `UndoRuns.finished` defers while the restore's intent has no result. Tests:
  `tests/unit/test_m39_finish.py` (the order, required and best-effort parts, closure replay,
  TA-V12, V13, V16's second half, V19 with a settings run crashed at six finishing boundaries,
  startup recovery, repeated and raced scheduling, the overdue job and `max_jobs=1`),
  `tests/contract/test_m39_finish_store.py` (`unfinished`, the job's shape and the closure
  replay on both backends), and the abandoned half of the old executing-step cancel test (in
  `test_m39_finish.py`). The temporal scenarios' teardown now asserts that every terminal run
  they leave is finalized; all pass. Settled while building:
  - **The governed hooks defer too.** A settings or people run that ends with its apply still
    awaiting read-back isn't settled `rejected` or `cancelled` before the read-back decides; the
    read-back's continuation finishes the run. The plan named only the undo hook.
  - **A deferred run isn't anchored** until it is finished, so a run is anchored once.
  - **The takeover runs in `_release` before the gate is taken**, since the attempt it would
    start is itself an admission and the gate refuses re-entry. A takeover that raises is
    logged and the run lock is still released; the sweep tries again.
  - **The demo fixture** adds its run live and records `finalized_at` by update, as a run store
    requires.
  - **Three tests changed:** the anchoring test (the run's own event is now last, after the
    closure) and two heartbeat tests whose kind sets gain `run_finish`.
- S8 (2026-12-17): the run view's steps carry `voided_approvals` (who approved, when, when
  voided and why) and `asking_again`; the run page shows each voided approval with its reason
  and a step asking again (`StepVoids`), and a cancel's outcome and per-step states
  (`CancelSummary`), from `ui/lib/cancel-view.ts`. The trace carries the step's `generation`,
  each attempt's key generation, each approval's `request_seq` and voiding (checked against
  `approval.voided`), and each read-back job's generation, an earlier generation's job marked
  `superseded` instead of a gap; a voided approval never counts as the one a send relied on.
  `tests/fixtures/temporal/comparison.py` renders the M38/M39 block into `results.md` from the
  frozen rows, the pins and the record's decisions, with a sync test
  (`tests/unit/test_temporal_comparison.py`): 30 rows, 15 changed, 30 agree. Docs: `results.md`'s
  M39 section, the threat model's T77 to T81 with T73 and T74 repointed, the record's "How M39
  uses this" marked done, the API reference (cancels, voided approvals, the trace's fields), the
  roadmap's M39 row and the design's status. Tests: `tests/unit/test_m39_views.py`,
  `ui/tests/cancel-view.test.ts`, `ui/tests/cancel-voids.render.test.tsx`. Settled while
  building:
  - **D10's "window that remains"** is the not-covered column of T77, not a row of its own:
    it is what the control doesn't close.
  - **The catalogue keeps M38's dispositions.** The record says accepted rows move from
    undecided to accepted; the comparison's decision column carries that, so the catalogue
    stays as M38 measured it.
  - **Some M38 test names still describe M38's behaviour** (for example
    `test_ta_r2_..._dispatches`). Their assertions are M39's; renaming them is left alone,
    since M38's frozen block and catalogue name them.
  - **The cancel controls stay on the run page** while a cancel is pending: resuming then
    finishes the cancel.
  - **Checks:** `make check` 4812 passed, 394 skipped, 11 xfailed; integration 462 passed,
    1 skipped; schema 372; UI 176 + 106 and build; check-docs 604/0; benchmarks identical. The
    first integration run failed `test_orphans_are_cancelled_after_five_minutes` once (it
    mixes the host clock with Postgres's `now()`); it passed three times alone and in the full
    rerun.

## Changes from revision 1

The owner reviewed revision 1 on 2026-12-13 and found five gaps, reproducing three.

1. **S4 would break three S5 scenarios (high).** TA-A7, P1 and P2 remove authority before the
   claim, so S4's dispatch check decides them. Their pins move to S4 (13 of 15), and S5 proves
   the check at commit. A proposer's loss at dispatch is `proposer_lost`.
2. **Re-admission with no attempt (high).** An intent with no attempt is re-admitted; one with
   attempts needs every attempt proven unsent and the last retryable. The resolver returns
   `readmit` before reading, and the read-back handler releases its lease and hands the run to
   the driver. The existing `intent` crash test changes.
3. **The approval gate could block system closures (high).** Human decisions and system
   closures are separate store methods; only human decisions carry the cancel and terminal
   conditions. Both are tested through Postgres.
4. **`run_finish` had no valid job shape (high).** A run-only job kind, a deterministic identity,
   and completion only when a tick sees `finalized_at`.
5. **Migration 0020 compatibility (medium).** The old signature is dropped; the new one defaults
   its fence to null and applies only immediate changes without it. Grants are re-issued and
   checked; existing SQL and store tests are updated.
6. **Smaller.** The `finalized_at` backfill skips only terminal runs with an open approval; the
   migration test is split between S1 (schema) and S4 (authorization and recovery); the cancel
   harness keeps the response's block and the oracle checks admissions against
   `stop.registered`; S7 expects `finalized_at` on terminal runs only.

## Changes from revision 2

The owner reviewed revision 2 on 2026-12-13 and found three gaps, reproducing all three.

1. **Re-admission could run out its deadline (high).** `execute` reconciles any intent, and the
   ordinary takeover waits for the step's 5-minute lease, the same as the verification window.
   S3 adds `Executor.readmit`, which takes the intent's 30-second lease, revalidates under it,
   and bypasses the step-level takeover. Tests re-admit after 31 seconds, directly and through
   maintenance.
2. **The backfill missed unsettled proposals (high).** A run cancelled with no open approval can
   still have its proposal `proposed`. Runs with an unsettled governed proposal or an undo
   record still `requested` stay unfinalized too, and the migration fixture includes that exact
   case.
3. **Maintenance scheduling (medium).** `run_finish` is built from stable times and reused if it
   exists, since its times are immutable; `readmitted`, `finished` and `submitted` join the
   runner's outcomes; releasing the read-back job's lease moves `due_at` on.
4. **Smaller.** Settings store tests get fenced intents; `close_stale_for_step` uses
   `record_system_closure`; `admitted` and `stop.registered` are recorded after their commit
   while the gate is held; the abandoned half of the existing cancel test moves to S7.

## Changes from revision 3

The owner approved revision 3's checkpoint structure on 2026-12-13 and asked for four
corrections before their checkpoints, without another full plan review.

1. **Re-admission could bypass prepare-only (high).** `readmit` now shares every fresh-dispatch
   check with `execute`: hash recomputation, prepare-only, the retired manifest, the
   implementation and input validation. TA-V14 adds the 31-second deployment-change case through
   both recovery paths.
2. **The backfill could hide a missing audit event (high).** A system closure without its
   `approval.closed` event leaves the run unfinalized, with that exact fixture. A replay builds
   the event from the stored approval, so its reason, and its payload hash, match.
3. **`run_finish` scheduling (medium).** `runs.created_at` is the last fallback time, and
   `run_finish` is exempt from the runner's deadline clamp, on success and on failure.
4. **One more settings caller (small).** `test_settings_runs.py`'s helper gets a fenced intent
   in S5.

Implementation notes added on 2026-12-13, after approval, at the owner's request (no new
revision): S3 revalidates the non-dispatch proof before any fresh-dispatch check can settle an
intent, and settles hash drift directly without weakening identity validation; S1's backfill
checks missing closure events per approval, by payload hash.
- Review fixes 1 (2026-12-18), authority and cancellation ordering:
  - **A run-ending refusal stopped nothing until the pass settled.** Independent steps after
    it were still admitted and sent. Every admission (a step, an approval request, an attempt,
    a recovered intent's) now asks one refusal, `refusal()` in `core/cancel.py`: a registered
    cancel, or a run-ending code on a failed step or already on a write's intent (written
    before its step fails, so a worker that dies between the two has still ended the run).
    Recovery applies such an intent before any sibling's, so the two defences each close the
    window; tests cover both orders of the intents, by direct recovery and by the sweep, and the
    intent check alone. The refused work fails with that reason, and a step behind one that
    ended the run fails with it too, not `upstream_failed`; writes already sent keep being
    read back.
  - **The standalone sweep had no authority reader in token mode**, so recovery there sent
    without D1. `with_authority()` in `api/main.py` installs the reader for the sign-in mode
    for both the API and `python -m gawe.maintenance`; a mode that can't provide one stops
    startup.
  - **The Postgres gate keyed a run by the caller's spelling of its id.** Postgres reads
    upper case, braces and no hyphens as one uuid, so a registration and an admission could
    hold different locks. `run_key()` canonicalizes the id for the gate and the engine's run
    lock, and the service passes the stored id.
- Review fixes 2 (2026-12-18), governed recovery and finalization:
  - **A settings activation committed before a crash recovered as `output_schema_invalid`.**
    The settings read-back now returns the activation's output rebuilt from the target on
    agreement, as the people adapter does, so recovery completes the run. Both adapters now
    give an agreement the code `readback_agreed`, not the default `readback_unavailable`.
  - **A cancel registered before planning was never finished.** The API asked the planner
    for a plan nobody would run, and a maintenance-only process raised
    `PlanningUnavailableError` on every pass. `advance` no longer plans a run with a
    registered cancel; its release finishes the cancel. A run whose plan was persisted before
    a crash, with some or none of its steps created, has the rest created (`_materialize`,
    idempotent, no IO) before the cancel takes steps over and fails each one; tested at both
    crash boundaries through a direct cancel, `advance` and the standalone sweep.
  - **The `run_finish` scheduler read only the oldest 200 unfinished runs**, so runs that
    already had a job hid the rest. `unfinished()` takes a keyset cursor on both stores, and
    the scheduler pages past runs with a job, adding at most a batch of new jobs a pass.
  - **A cancel reported `cancelled` before the run was finished.** `cancel_outcome()` reports
    `cancelled` only when the run is cancelled and `finalized_at` is set, `pending` until
    then, in the cancel's response and the run view alike.
  - **The heartbeat alarm planned for `run_finish` was missing.** `RunFinishJobs.overdue()`
    counts runs still unfinished past their job's deadline, read from the runs.
- Review fixes 3 (2026-12-18), evidence consistency:
  - **The run view could show a superseded generation's evidence.** Verification views carry
    their `generation`, and a step shows only its current generation's.
  - **The trace's approval audit check depended on the database session's timezone.**
    `expires_at` is serialized in UTC both when `approval.requested` is recorded (unchanged for
    GAWE's UTC clock) and when the trace derives it again.

