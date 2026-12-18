# M39 design: How long authority lasts in a run, enforced

Status: **Built (2026-12-17), S1–S8, as revision 6 describes; the plan's Progress records what was settled while building.** Revision 6: the owner's review of revision 5 asked for two integration fixes and two clarifications, all made here, and said they don't need another full design review before planning. Build plan: [m39-plan.md](m39-plan.md). Base: `main` with M38 merged, plus
the decided authority lifetime record ([m38-authority-lifetime.md](m38-authority-lifetime.md),
decided 2026-12-13 and revised after review the same day). Revisions 1–5 were reviewed on
2026-12-13; what changed is listed under [Changes from revision 1](#changes-from-revision-1),
[revision 2](#changes-from-revision-2), [revision 3](#changes-from-revision-3),
[revision 4](#changes-from-revision-4) and [revision 5](#changes-from-revision-5).

M39 makes GAWE do what the record decided: **the original authorization as a ceiling, for
people.** A run may never do more than its requester and approver were allowed when a step was
decided and approved, and does less once either has lost what the step relied on. M39 also
makes a stop end a run at the next boundary, and fixes two dispatch bugs: a superseded approval
can still authorize a send, and two approval requests made at the same instant are ordered
arbitrarily.

## 1. The problem

M38 measured 25 scenarios and found that after approval, GAWE reads no person again for
ordinary work: an approved step is sent after its requester is disabled, after its approver
loses the role, on a retry, and by recovery after a restart. A cancel waits for the pass it
arrives in, so steps the pass reaches are sent, and the response can report the run
`completed`. The record decided which of those rows are wrong; 15 of them change here.

The acceptance criterion above all others: **a voided approval never authorizes another
dispatch, after restoration, retry or restart.**

## 2. What the code does today

Read-only investigation, 2026-12-13, extended after the review of revision 1. Every row comes
from reading the code; rows marked "reproduced" were also run by the owner.

| Concern | Today | Where |
|---|---|---|
| Live checks before a write | `_execute_write` checks the signed decision and the approval before **each** attempt (`fresh_dispatch`), then starts the attempt, then reads M22's conditions just before sending. Nothing reads a person | [executor.py:245](../src/gawe/core/executor.py), [:437](../src/gawe/core/executor.py), [:394](../src/gawe/core/executor.py) |
| Which writes take that path | Every write tool version still in use has a read-back adapter: the three apps' writes and the two governed tools. (`email.send` 1.0.0 has none and is refused before any send.) Reads go through `_run_attempts`, which retries on its own, with no per-attempt check | [contract_review/\_\_init\_\_.py](../src/gawe/apps/contract_review/__init__.py), [wiring.py:466](../src/gawe/api/wiring.py), [executor.py:566](../src/gawe/core/executor.py) |
| Which approval authorizes a send | `require_approved` takes **any** approved request for the action hash; `state_for` reads only the latest. A later pending or rejected request doesn't stop dispatch | [approvals.py:455](../src/gawe/core/approvals.py), [:478](../src/gawe/core/approvals.py) |
| Which request is the latest | `latest_request` takes the maximum `requested_at`. Two requests with the same timestamp tie, and `max` keeps the first it meets, so `state_for` can return the older one after the newer was rejected (reproduced). The table has no other order | [approvals.py:282](../src/gawe/core/approvals.py), [0001_init.sql:137](../migrations/sql/0001_init.sql) |
| Voiding an approval | No such state. An approval is decided once (0017's trigger). `decider_revision` is recorded on every approval, compared only by `apply_people_change` | [0017:72](../migrations/sql/0017_people_changes.sql), [:348](../migrations/sql/0017_people_changes.sql) |
| Asking again | Exists only for `recipient_changed`: the step goes back to READY with `reapproval_required`, and the preparer is called with `reapproval=True`. Email's preparer writes the flag **into the action** (`delivery.reapproval_required`), and the rule `changed-recipients-need-legal` asks legal whenever it is set. Combined with TA-S2's finance rule the decision is `deny`, `engine.conflicting_approvers` (reproduced) | [email_preparation.py:29](../src/gawe/apps/contract_review/email_preparation.py), [policies.yaml:101](../src/gawe/apps/contract_review/policies.yaml), [policy/engine.py](../src/gawe/core/policy/engine.py) |
| Operation identity | `operation_identity(action_hash, plan_version)` is derived separately in five places: the executor's legacy check, the verification intent and its continuation, the undo record (`undo_identity` from the action hash), the grant expiry (`grant_key`), and the trace. None knows about a second authorization of the same action | [executor.py:256](../src/gawe/core/executor.py), [verification.py:140](../src/gawe/core/verification.py), [:191](../src/gawe/core/verification.py), [:495](../src/gawe/core/verification.py), [expiry.py:62](../src/gawe/core/expiry.py), [trace.py:74](../src/gawe/api/trace.py) |
| The write intent | `prepare` returns an existing intent if there is one, and then the step can only reconcile | [verification.py:140](../src/gawe/core/verification.py) |
| What an attempt records | Status, error, times and output hash. Nothing says whether a failed attempt could have reached the target: a pre-dispatch rejection and a failure after the target accepted are stored identically (reproduced). Nor whether it may be retried: `TransientConnectorError` and `ConnectorError("transient")` both close as `failed`, `transient`, and only the exception's class, lost in a crash, decided the retry (reproduced) | [records.py:77](../src/gawe/core/records.py), [executor.py:344](../src/gawe/core/executor.py) |
| How a pass ends | `_settle` pauses for approval, completes the run or waits for read-back, then the pass releases the run lock. Nothing after the last admission looks for a cancel. A terminal status has no way out: `COMPLETED` to `CANCELLED` is illegal | [orchestrator.py:900](../src/gawe/engine/orchestrator.py), [statemachine.py:81](../src/gawe/core/statemachine.py) |
| A job's result | Once an intent has a result, neither the result nor its evidence can change (`terminal job result cannot change`). Before that, evidence can be added; refusal proof, once written, can't change and fixes the result to come (reproduced) | [maintenance.py:100](../src/gawe/core/maintenance.py) |
| Undo settlement | When an undo run ends, `UndoRuns.finished` settles the original step's undo record: `used` if the restore was read back, otherwise `failed`, with `step.undone` or `step.undo_failed` on the original run. A restore still awaiting read-back is settled `failed` then, and `_settle_undo` can later mark only a `requested` record `used`, so a late agreement can't correct it (reproduced: target restored, original run reports `step.undo_failed`) | [undo.py:274](../src/gawe/api/undo.py), [verification.py:219](../src/gawe/core/verification.py) |
| Bookkeeping after a run ends | `cancel` moves the run to CANCELLED, then closes approvals, then runs the completion hook (which settles governed proposals). Startup recovery picks up only runs not yet terminal. A crash between those writes leaves an open approval that can still be decided, or a settings proposal left `proposed`, and nothing returns to it (reproduced) | [orchestrator.py:280](../src/gawe/engine/orchestrator.py), [recovery.py:16](../src/gawe/engine/recovery.py) |
| Immediate people changes | Removals and disables are applied in the request, through the same `apply_people_change`, with no run and no intent | [people_runs.py:352](../src/gawe/api/people_runs.py) |
| Dispatch ownership | `renew_dispatch` fences each invocation against takeover (`lease_owner`, revision, no result) **before** the tool is called. Nothing inside the tool's own transaction checks it again, so a worker paused after the fence can still apply a governed change after recovery has taken over (reproduced) | [verification.py:247](../src/gawe/core/verification.py) |
| Undo lookup | `UndoService.request` picks the first undo record matching the step and action hash; restores use a separate `reversal_key` | [undo.py:102](../src/gawe/api/undo.py), [verification.py:116](../src/gawe/core/verification.py) |
| Refusals on the intent | A recorded refusal resolves to `not_dispatched`, a terminal failure | [verification.py:336](../src/gawe/core/verification.py) |
| Governed changes | `apply_people_change` takes the tenant lock and refuses `approval_void` on any change to the decider; it doesn't read the proposer. Settings `activate` checks only the base version, without the lock. After a crash, both read-backs see a change still proposed and report a **disagreement**, so a refused apply whose result was never recorded ends `verification_blocked` | [0017:302](../migrations/sql/0017_people_changes.sql), [settings_store.py:224](../src/gawe/db/settings_store.py), [settings_runs.py](../src/gawe/api/settings_runs.py), [people_runs.py](../src/gawe/api/people_runs.py) |
| Who changes people | Every role and status change takes the tenant lock: `apply_people_change` and the operator commands. Sign-in linking only makes an invited person active | [commands.py:94](../src/gawe/admin/commands.py), [:322](../src/gawe/admin/commands.py), [linking.py:186](../src/gawe/auth/linking.py) |
| Cancel | Takes the run lock, which a pass holds from start to end; refuses with `RunBusyError` if a step is executing; then fails what's left, closes open approvals and returns the run | [orchestrator.py:265](../src/gawe/engine/orchestrator.py), [service.py:636](../src/gawe/api/service.py) |
| M38's cancel harness | Records `stop.arrived` before calling `cancel`, so arrival is seen before anything is registered | [cancel.py:31](../tests/fixtures/temporal/cancel.py) |

## 3. Goals

1. Before every write attempt, re-read the requester and the approver the step relied on, and
   refuse a send that either no longer supports.
2. Re-read the proposer and the approver of a governed change inside the transaction that
   applies it, serialized against people changes, with a recovery that can't lose a refusal.
3. Make a voided approval permanently unusable, and let only the latest request, in a durable
   order, authorize.
4. Ask again after invalidation through a path of its own, always ending in a human approval,
   and send under a new operation identity that every component agrees on.
5. Let a stop end a run at the next boundary, with registration and admission strictly
   ordered, and report what was confirmed, uncertain, not sent and stopped.
6. Keep M38's results as measured, and generate a before-and-after comparison.

## 4. Not in this milestone

- The authority check on reads. A read isn't an effect to stop; the record's check is before
  every *write* attempt. Reads are still stopped by a cancel (D7).
- Settings and rules stay as decided: settings pinned at run start, signed decisions keep
  their rules while they are valid (TA-S1, TA-S2).
- Token mode passes the check trivially: its roles come from a file that doesn't change while
  it runs. Two processes driving one run (M38 D8) isn't tested, though D7's lock works across
  processes.
- The target's own window, from GAWE's last check to its acceptance. Named, not closed (D10).

## 5. Decisions

### D1. The authority check at dispatch

A new `AuthorityCheck`, called in `_execute_write` before each attempt starts, next to the
existing approval check and before M22's condition check. It reads, for the step's run:

- **The requester** (`run.acting_user_id`): active, and the original roles (`runs.roles`), the
  current roles and the tool's `required_roles` share at least one role. A role granted later
  can't stand in for one that was revoked: someone who had `case_manager` at the start, lost it
  and gained `legal_reviewer` no longer qualifies for `email.send`, though `legal_reviewer`
  would satisfy the tool. With no `required_roles`, only status counts.
- **The approver** (`decided_by` of the authorizing approval, D3), when the decision needs
  approval: active, and still holds the approval's `approver_role`. An unrelated change doesn't
  matter (TA-A5).

The result, in this order of precedence:

| Result | When | Step | Run |
|---|---|---|---|
| `requester_lost` | The requester is readable and fails the check | Failed | Ends (D5) |
| `authority_unreadable` | Either person can't be read | Failed | Ends (D5) |
| `approver_lost` | The requester passes and the approver fails | Its approval is voided; it asks again (D4) | Continues |
| passes | Both hold | Sent | — |

A proven loss beats an unknown, and an unknown beats a recoverable loss. For
`gawe.people.apply`, `approver_lost` becomes `approval_void`, terminal, as M33 refuses it at
commit: there is no second approval for a people change.

The check reads people through a small reader: OIDC mode reads `users` and `user_roles`; token
mode returns the file's roles, always active. It audits only a refusal (`authority.refused`,
with the code and which person, never their roles), so the benchmark baselines don't change.

### D2. Proof of non-dispatch, recorded, never inferred

The check runs before the attempt starts, and the result is written on the write intent
(`not_dispatched`, with the code) before anything else changes.

**A durable non-dispatch mark.** Migration 0019 adds `executions.reached_target`, set in the
same write that closes an attempt:

- `false` only where GAWE can prove the target was never reached: the tool raised a
  `ToolPreDispatchError` (its declared contract), a refusal code, or `recipient_changed`, or
  D6's recovery proved a governed change not applied;
- `null` everywhere else, including every attempt closed before M39, a lease takeover
  (`lease_expired`), and any exception that may have followed acceptance.

`null` means "may have reached it". Missing proof, legacy rows included, defaults to
reconciliation only.

**Retry eligibility is recorded too.** The same write sets `executions.retryable`: `true` only
for a `ToolTransientError` within the retry budget, as the executor decides today; `false` or
`null` otherwise. A permanent pre-dispatch failure is settled before its attempt is closed: the
intent's result (`not_dispatched`, with the code) is written first, then the attempt. So after a
crash at any point, a permanent failure is either already settled, or its attempt is still
`started` and reconciles; it is never mistaken for a retry.

**Voiding and re-admission need that proof.** An intent can be voided only if every attempt
under its operation key has `reached_target = false`, or there is none. It can be re-admitted
only if, in addition, its last attempt (if any) has `retryable = true`, and it carries no
recorded refusal: refusal evidence on the intent always settles it, as the resolver does
today, and wins over re-admission. Any other
intent reconciles through read-back, and an invocation already admitted may finish (the record,
contract item 5).

**If the refusal can't be recorded** (the database is failing), nothing is sent and the worker
stops. On recovery, an intent with no result whose attempts all carry `false` is
**re-admitted through D1**, not reconciled: the check runs again on fresh reads and its result
is recorded then. Re-admission is a new dispatch in every respect. First the worker takes the intent's lease.
**If it can't, it stops and changes nothing**: another worker owns the intent and may be sending
under it. Holding the lease, it then requires:

- the original retry budget: attempts under the key count across re-admissions;
- the approval unexpired (`enforce_expiry`, as for a fresh dispatch);
- the intent's dispatch deadline not passed;
- no registered cancel (it is an admission, D7).

If any of those fails, the owner settles the intent `not_dispatched` with that code, which is
safe because every attempt is proven unsent.

**Only the owner settles an intent.** Every write that settles an intent, here, in D5 and in D6,
is conditional on the writer's `lease_owner` and the intent's revision. A worker that loses
ownership (a lease conflict, a revision conflict, or D6's `dispatch_fenced`) exits through
`ConcurrentExecutionError`, as a lost claim does today, without touching the intent, its
attempts or the step. `authority_unreadable` therefore never loses a refusal,
and earlier sends in the run keep reconciling (D5).

### D3. A durable request order, and only the latest request counts

Migration 0019 adds `approvals.request_seq`, a number per step assigned when a request is
inserted (one more than the step's highest), with a unique index on (step, `request_seq`). Two
requests can't share a number; a race to insert one fails on the index and is retried. A
trigger makes `request_seq` immutable after insertion.

**Existing rows.** The migration numbers them by `requested_at`, then `id`. Approval ids are
random, so for requests that share a step and a timestamp that order means nothing. The
migration therefore marks such a tie **ambiguous** when it matters: when the step isn't
finished and the tied requests are for its current action hash. Within an ambiguous tie, the
order is fixed by decision, never by id, from the least to the most conclusive: approved, then
pending, then rejected. Every approved request in the tie is voided (`void_reason =
'ambiguous_order'`). So:

| Tie on a waiting step | Latest after migration | The step |
|---|---|---|
| approved and rejected | rejected | Rejected, whichever id sorts first |
| approved and pending | pending (at most one: the existing unique pending index) | Waits for that decision |
| approved and approved | an approval, voided | Asks again (D4) |
| pending and rejected | rejected; the pending one is closed by the system (`ambiguous_order`) | Rejected |

A rejection in a tie always wins, and a tie never authorizes a send. Ties on finished steps are
numbered by `requested_at`, then `id`, and left alone; they authorize nothing. The migration
has its own test (D9).

`request_seq` is the only order, everywhere a "latest" is chosen:

- `latest_request` and `step_decision` (and through them `state_for`, the trace and the
  run page's history);
- `require_approved`, which takes the **latest** request for the action hash and accepts it
  only if it is approved, not voided and unexpired (or resuming an attempt already admitted,
  as today). An older approval never counts once a newer request exists, whatever its state;
- the governed checks at commit (D6), in SQL, which read the latest request by `request_seq`.

Migration 0019 also adds `approvals.voided_at` and `approvals.void_reason`. A trigger lets
them be set once, only on an approved approval, and never cleared. `state_for` reports
`voided` for a voided latest request. Restoring the role, a retry, a restart or recovery can't
revive it: nothing reads a voided approval as approved. A revocation undone before any check
sees it voids nothing (the record, contract item 2).

### D4. Asking again after invalidation is its own path

Recipient changes keep their path, untouched. Invalidation gets a separate one, so the
preparer's `reapproval` flag and the email rule never see it:

1. **Recorded first:** the intent's result (`not_dispatched`, `approver_lost`), then, in one
   step transition, the approval voided, the step back to READY with
   `preparation.authority_reapproval` set (not `reapproval_required`), no decision, and the
   step's `authorization_generation` incremented (D5 gives the order and the crashes).
2. **Prepared again** with `reapproval=False`: an email's directory is expanded afresh, as for
   any decision, so a changed directory still shows up as a changed action.
3. **Decided again under the current rules.** TA-S2's "signed decisions keep their rules"
   covers a decision still valid; once its approval is void, the decision is gone with it. If
   the rules now name a different approver role, the request goes to that role.
4. **Always a human approval.** The record promises a fresh approval after invalidation, so a
   more permissive policy can't remove it. The evaluation context carries the voided
   approval's role; when the fresh decision is `allow`, the engine seals it as
   `needs_approval` from that role, with the rule id `engine.reapproval_floor`. A `deny` stays
   a deny, and `needs_approval` keeps the role the rules name. The floor is applied inside the
   engine, so it is signed like any decision.

With the TA-S2 rules, the reproduced conflict goes away: the step is decided without the
recipient flag, so `changed-recipients-need-legal` doesn't match and finance is asked.

### D5. One operation identity, carrying the generation

Migration 0019 adds `steps.authorization_generation` (default 0). A single function,
`operation_identity(action_hash, plan_version, generation)`, is the only source of a write's
identity; with generation 0 it returns today's value byte for byte, so every existing intent,
undo record, grant and benchmark record keeps its key. Every place that derives identity takes
the generation from the step, or from the intent it is reading:

| Component | Change |
|---|---|
| Executor | The legacy-write check compares only the current generation's keys; attempts under an earlier generation's key are history, not a legacy row |
| Verification | An intent's identity includes its key, so `prepare` and `find` see only the current generation's intent. Continuation (`acknowledge`) treats an earlier generation's settled intent like a refreshed hash: done, not pending |
| Undo (M26) | `undo_identity` includes the generation when it is above 0, so a refused generation's record, marked unavailable, never stands in for the successful one. `UndoService.request` looks the record up by the step's current operation key, not the first match on step and hash |
| Undo settlement | The original step's undo record is settled once, by whichever learns the restore's final outcome: the read-back that settles the restore's intent (agreement: `used` and `step.undone`; anything else final: `failed` and `step.undo_failed`, on the original run), or, if the restore was never admitted or was proven not sent, the undo run's end. `UndoRuns.finished` leaves the record `requested`, and records no event, while the restore's intent is admitted and has no result. A cancelled undo run whose restore is still being read back therefore settles when the read-back does, and a late agreement reports `step.undone` |
| Restores | A restore step's key, `reversal_key`, takes the restore step's own generation as well, so an undo run whose approval is invalidated asks again and sends under a new key. Generation 0 keeps today's key; "already undone" is read from the undo record's state, not from the generation-0 key alone |
| Grant expiry (M22) | `grant_key` is the generation's operation key, so expiry revokes the grant that was sent |
| Trace | Lists each generation's keys; an earlier generation's intent shows as superseded by invalidation, not as an identity mismatch |
| Read-back jobs | The intent's payload carries the generation when it is above 0 |

**Order and crashes.** The intent's result is saved first, the step transition second, the
audit last, as the resolver does today. A crash after the result: recovery finds an intent
that says `approver_lost` and finishes the transition. A crash after the transition and before
the audit: the step is READY at the new generation, and the old intent has a result but no
`evidence_seq`. Today `acknowledge` skips such an intent. M39 makes recovery finish it
explicitly: an earlier generation's intent with a result and no `evidence_seq` gets its audit
event recorded (once, idempotently), without touching the step, and is then marked continued. The run ends instead
(`requester_lost`, `authority_unreadable`) the same way, with the rest of the run's steps
failed with the same code, open approvals closed, and steps already sent still reconciled.

**A new key only after proof.** The target sees the next generation's key only after GAWE has
recorded that the previous one was never sent (D2), so a duplicate effect would need the
target to have accepted something GAWE proved it never sent.

### D6. Governed changes are checked when they're applied

Both governed tools re-read people inside the transaction that applies the change, after taking
the tenant lock, so a concurrent role change waits for them or they wait for it:

- **People changes** (`apply_people_change`, replaced by migration 0019): adds the proposer's
  check (active, still `admin`), refusing `proposer_lost`. The approver keeps M33's
  exact-revision rule and `approval_void`, terminal.
- **Settings changes** (`SettingsVersionStore.activate`): takes `people_lock_tenant` first,
  then checks the proposer (active, `admin`) and the approver of the latest request (active,
  `security_admin`), refusing `proposer_lost` or `approver_lost`.

D1's dispatch check runs for these tools first, so most losses are caught before the
transaction; the check at commit is the one that counts. Tests remove authority between the two
(D9) so the early check can't hide a missing late one.

**Which applies are fenced.** Only run-backed changes: a people change with a run (the stored
`needs_approval`) and every settings change. Immediate removals and disables (M33) are applied
in the request, through the same `apply_people_change`, with no run and no intent; the
function requires the fence arguments exactly when the change has a run, and leaves immediate
changes as they are. The proposer check (above) also applies to run-backed people changes only:
an immediate change is applied in the proposer's own request.

**Fencing the apply.** The dispatch fence in `renew_dispatch` runs before the tool is called,
so a worker paused between the fence and its transaction could otherwise apply after recovery
had taken over, in one process as well as two. The fence is therefore repeated **inside** the
apply's transaction, after the tenant lock:

- the tool call carries the intent's id, its `lease_owner` and the step's generation;
- the transaction locks the intent's row and applies only if the intent has that owner, no
  result, isn't continued, and is for that generation and action hash; and its lease hasn't
  expired and its dispatch deadline hasn't passed, **by a time read after both locks are held**.
  The worker can wait on the tenant lock for longer than its lease, so a time taken at the call
  would be stale. The store reads the clock inside the transaction, once both locks are held,
  from the same clock `renew_dispatch` uses (the engine's clock, so tests can move it). For a
  people change the store takes both locks and checks the fence in that transaction, then calls
  `apply_people_change`, which takes the tenant lock again (it already holds it). Otherwise it
  refuses `dispatch_fenced` and rolls back;
- `dispatch_fenced` is an ownership conflict, not a refusal: the worker exits without
  recording anything (D2), and the intent's owner settles it;
- recovery takes the intent over **before** it reads: it changes the `lease_owner` in a
  committed write (waiting on the row lock if an apply holds it). From then on, any earlier
  worker's apply fails its fence.

So an apply either committed before the takeover, and the read-back sees it applied, or it
fails its fence after. `people_lock_tenant` orders the apply against role changes; the intent's
row lock orders it against recovery. Both run in the same database, so this works for the
in-memory stores (one lock each) and Postgres alike.

**The transaction contract.** A refusal rolls the transaction back: nothing is applied. Then:

1. The tool reports the refusal code; the executor, still the owner, records it on the intent
   (`not_dispatched`, with the code, conditional on its ownership), and maps it: `proposer_lost` ends the run, `approver_lost` on a settings
   change voids and asks again (D4), `approval_void` on a people change is terminal. The
   resolver's refusal handling learns that `approver_lost` resolves to "ask again", not to a
   terminal failure.
2. **A crash between the rollback and step 1** leaves an attempt started and no result.
   Recovery takes the intent over (the fence above), then reads under the tenant lock. Once the
   takeover is committed no earlier worker can apply, and any apply that held the lock has
   finished. A change still `proposed` is then **proof that it was not applied**, and the
   read-back says so (`not_applied`) instead of `disagreement`. An intent's result can be written only once
   (its result and evidence are immutable after that), so recovery, now the owner, works in
   three writes:
   1. **evidence, no result:** `not_applied`, with what was read under the lock. Like refusal
      proof, it can't change once written, and it limits the result to come to
      `not_dispatched`;
   2. **the checks:** D1 and D6 again, on fresh reads;
   3. **the result, once:** `not_dispatched` with the code they give, in D1's precedence:
      `proposer_lost`, `authority_unreadable` (the run ends, as in D1), `approver_lost` (asks
      again), `approval_void` (people, terminal), or, if both people still
      hold, `governed_not_applied`, a terminal failure (the cause, a refusal, a moved base or an
      error, is unknown, and the proposer can propose again). Then the unfinished attempt is
      closed from that result with `reached_target = false`, the durable proof D2 asks for
      before a step can be voided and asked again.

   A crash after write 1 leaves the evidence and no result: the next recovery skips the read,
   since the evidence already proves "not applied", runs the checks on fresh reads, and writes
   the result once. A crash after write 3 is today's case: the resolver finishes the
   bookkeeping from the result.

This is sound only because GAWE owns the target, its lock and the intent's row; it is never
used for an outside target.

### D7. A stop ends a run at the next boundary

Migration 0019 adds `runs.cancel_requested_at` and `runs.cancel_requested_by`.

**Registration and admission are strictly ordered.** Each run has one cancel gate, a
reader-writer lock: in Postgres, an advisory lock on the run, taken shared or exclusive; in the
in-memory stores, a reader-writer lock per run. Postgres releases advisory locks when the
connection ends, so a crashed holder can't keep a run locked.

- **Registering** takes the gate exclusively, records the request, commits, then releases it,
  and audits `run.cancel_requested`. That commit is the moment the record calls "registered".
- **Admitting** takes the gate shared, reads the request, and if there is none, writes the
  record that starts the work, commits, then releases it. Admission covers everything new:
  starting a step (PENDING to READY), requesting an approval (including D4's fresh request),
  and starting an attempt, a retry and a read's retry included. `_run_attempts` admits each of
  its attempts, so reads stop too.

Either the admission commits first, and that work was admitted before the cancel; or the
registration commits first, and the admission sees it and starts nothing. The sequence "check
clear, cancel commits, attempt starts" can't happen, because the check and the start are in
one admission that the registration waits for.

**Terminal transitions go through the gate too.** Completion happens while the pass holds the
run lock, and a terminal run can't become cancelled. So every transition of the run into a
terminal status (`_finish`, and the run ending on `requester_lost` or `authority_unreadable`)
takes the gate shared and reads the request first:

- if a cancel is registered, the run ends `cancelled` instead, and each step is reported by its
  own state (D7's response), so nothing that ran is hidden;
- if not, the terminal transition commits while the gate is held, and a registration that
  comes after it finds the run finished and reports `already_finished`.

Either order is decided by the gate, never by timing.

**Finishing, on every exit.** A pass can end without another admission: it can pause for the
last approval it requested, complete, or wait for read-back. So the check isn't left to the
next admission. Every exit from `advance` goes through one release:

1. take the cancel gate **shared**;
2. read the request; if there is one, finish the cancel under the run lock the pass holds;
3. release the run lock;
4. release the gate.

`cancel` registers under the gate **exclusively**, then tries the run lock without waiting.
Because a pass holds the gate while it checks and releases, the two can't miss each other:

- if the registration commits first, the pass's release sees it and finishes the cancel;
- if the pass's release takes the gate first, the registration waits for it, by which time the
  run lock is free, and `cancel` takes it and finishes the cancel itself;
- if another `advance` takes the run lock in between, that pass's own release finishes it.

`cancel` returns `cancelled` when it finished the cancel, and `pending` when a pass holds the
run lock and will. The release runs only in an `advance` that **acquired** the run lock, on
every return after that, a stale-run conflict included. An `advance` that fails to take the run
lock ("another driver is already advancing this run") returns at once and releases nothing. If
the caller crashes after registering, the next `advance` finishes it on entry.

**A step left executing.** A cancel may find a step `executing` with nobody holding the run
lock: a crashed worker, or one in another process. The existing lease rule decides which
(`_take_over_if_stale`): recorded activity within the lease means the worker may be alive.

- **Live** (activity within the lease): the cancel is registered and reported `pending`, with
  that step `running` or `uncertain`. The worker's own pass, or the next `advance`, finishes it
  once the step settles.
- **Abandoned** (no activity within the lease): finishing the cancel takes the step over as
  recovery does today. A write with an intent reconciles through read-back under the intent's
  own lease (D2), and is reported by what read-back finds. Anything else has its open attempt
  closed `lease_expired` (`reached_target = null`) and the step failed `cancelled`.
- **Who finishes it** when no one calls `advance` again: the maintenance sweep (below).

**When a cancel, or any end, is finished.** Ending a run is several writes: the steps, the open
approvals, the run's status, the completion hook (anchoring, and settling a governed proposal)
and, for an undo run, the undo record. A crash between them must not leave work that nothing
returns to. So:

- **Order:** open approvals are closed **before** the run becomes terminal, in the same
  finishing pass, so no crash can leave a terminal run with an approval still open.
- **Refused after the end:** deciding an approval of a terminal run is refused (`run_finished`),
  whether or not it was closed, so a saved approval id can't be used even if a closure was lost.
- **A durable "finished" mark:** migration 0019 adds `runs.finalized_at`, set as the last write,
  once the completion hook has run. A run is **finished** only when it is terminal and
  `finalized_at` is set; a cancel is finished only then.
- **The maintenance sweep** advances every run with a registered cancel that isn't terminal, and
  finishes every terminal run without `finalized_at`: it closes any open approval, runs the
  completion hook again, and sets the mark. Every part is idempotent (closing skips decided
  approvals; settling a proposal returns if it is already settled; audit events are recorded
  once). Startup recovery does the same for terminal runs without the mark.

This applies to every ending, not only a cancel: a crash after `_finish` leaves the same gap
today.

Finishing fails every step not yet admitted with `cancelled`, closes open approvals and ends the
run. Steps already sent and awaiting read-back are not failed: their read-back goes on after the
run is cancelled, and the run view's cancel block reports them until they settle. A step still
executing (another worker's, or a crashed one) no longer refuses the cancel.

**The response** keeps today's run view and adds a `cancel` block: its `outcome`
(`cancelled`, `pending`, or `already_finished` if the run had ended before the request) and,
per step, exactly one of:

| State | Meaning |
|---|---|
| `confirmed` | A write sent and read back in agreement |
| `disputed` | A write sent, with target evidence that disagrees (`verification_blocked`) |
| `uncertain` | A write admitted that may have reached the target, not yet read back or read back unknown |
| `running` | Admitted and not yet returned: a read in progress, or a write before any attempt result |
| `completed_read` | A read that ran and returned; reads have no read-back of their own |
| `failed_read` | A read that ran and failed |
| `not_sent` | A write proven not dispatched (D2) |
| `stopped` | Never admitted |

The cancel's **response** is a snapshot taken when `cancel` returns; the **run view** carries the
same block and is updated until every step has a final state. `running` appears only in a
`pending` snapshot. `uncertain` can also be **final**: a write whose read-back ended unknown
after its verification deadline stays `uncertain` in a cancelled run, as the step stays
`verification_unknown`. Every step maps to one state from its
status, its attempts' `reached_target` and its intent's result; the plan gives the full table.
TA-C3's cancel, sent while step 1's read is held before its tool call, returns `pending` with
step 1 `running`; the run view then shows step 1 `completed_read` and step 2 `stopped`.

**The harness.** M38's cancel harness records `stop.arrived` before calling `cancel`. M39 adds
`stop.registered`, recorded when the registration commits, and the stop scenarios wait on it
before driving the pass on. `stop.arrived` keeps its meaning. Where a scenario checks the
response's snapshot (TA-C3, V17), it also waits for `stop.returned`, the cancel's response,
before releasing the barrier that holds the read, so the snapshot is taken while the read is
still `running`.

### D8. Freezing M38 and the comparison

[results.py](../tests/fixtures/temporal/results.py) renders M38's block from `pins.py`, the
catalogue's dispositions and the current test names. Any of those can change in M39, so M38's
block stops being generated:

- The block in `results.md` is frozen as it stands, and a test checks it against a fixed
  sha256 of its text. M39 can't rewrite it by renaming a test or changing a disposition.
- M38's observations, dispositions and test names are also copied, unchanged, into
  `tests/fixtures/temporal/m38_frozen.py`, as data for the comparison.
- `pins.py` then holds M39's expected outcomes. The 15 changed rows get new pins; the 10
  controls and the 5 accepted rows keep theirs.
- A new generated block in `results.md`, between its own markers, shows each row's M38
  observation (from the frozen copy), its M39 outcome, the record's decision, and whether they
  agree. That table is M39's acceptance evidence.

### D9. New scenarios

M38's harness is reused, with D7's `stop.registered` added. Beyond the 15 changed rows:

| Id | What it shows |
|---|---|
| TA-V1 | Approver loses the role, the step is voided, the role is restored, then a retry and a restart: the voided approval never authorizes; only a fresh one does |
| TA-V2 | Two requests for one action hash, the latest pending, then the latest rejected, with distinct and with **equal** timestamps: dispatch refuses every time, and `state_for` agrees |
| TA-V3 | Revoke and restore between two checks: nothing is voided, the step is sent |
| TA-V4 | Requester loses `case_manager` and gains `legal_reviewer`: refused; a substitute role doesn't rescue the original |
| TA-V5 | Requester and approver lose authority together: `requester_lost` wins. Requester unreadable and approver lost: `authority_unreadable`. Unreadable and the refusal can't be recorded: recovery re-admits through D1 |
| TA-V6 | Reapproval to a successful send, with a crash after each recorded stage (result, transition, fresh request, fresh approval, inside the new send). Exactly one effect, under the new key, for: an email; a reversible CRM write, whose undo then works; an IT grant, through its expiry, which revokes the grant sent; and one action invalidated twice in a row (generation 2) |
| TA-V7 | TA-S2's finance rules, then the approver lost: decided again without the recipient flag, finance asked, no conflict. A policy changed to `allow`, then the approver lost: still a human approval, from the voided approval's role |
| TA-V8 | Proposer, then approver, loses authority after D1 passes and before D6 takes the lock, for a people change and a settings change: refused at commit with the right code and the right next step |
| TA-V9 | A settings activation refused, then a crash before its result is recorded: read-back under the lock proves it not applied, and recovery records the check's result once. Also a crash **after** the `not_applied` evidence is written and before the result: the next recovery runs the checks and writes the result once, and no write tries to change a result |
| TA-V10 | A role removal racing a settings activation: one waits for the other; the activation never commits with an approver who had lost the role |
| TA-V11 | A cancel registered between a check and an attempt (the race in D7), for a write, a read's retry and an approval request: nothing admitted after registration |
| TA-V12 | A cancel registered, then the caller crashes: the next advance finishes it |
| TA-V13 | A cancel while another worker's step is executing: registered, reported `pending` with that step `uncertain`, finished when it settles |
| TA-V14 | A crash just after an attempt is closed as failed, four ways: a retryable pre-dispatch rejection (`TransientConnectorError`), which recovery re-admits through D1; a permanent one (`ConnectorError("transient")`), already settled `not_dispatched` and never retried; a failure after the target accepted (`null`), which only reconciles; and an intent carrying refusal evidence, which settles and isn't re-admitted. Re-admission past the retry budget, the approval's expiry, the dispatch deadline or a registered cancel settles `not_dispatched`; re-admission without the lease changes nothing |
| TA-V15 | A worker stalled after `renew_dispatch` and before the tenant lock; its lease expires, recovery takes over and reads `not_applied`; the worker resumes: its apply fails `dispatch_fenced`, nothing is applied, and it can't overwrite recovery's result, its attempt or the step. Then the reverse: recovery wins the lease while the stalled worker would settle a refusal; the worker exits unchanged. And with **no** takeover: the worker waits on the tenant lock past its lease and its deadline, then resumes; the fence reads the time after the locks and refuses `dispatch_fenced`. Run beside TA-V9's genuine crash. An immediate removal and an immediate disable still apply with no run and no fence |
| TA-V16 | An undo run whose restore approval is invalidated: asks again, restores once under the new key, and the original step reads as undone. And an undo run cancelled while its accepted restore is awaiting read-back: the record stays `requested`; a late agreement marks it `used` and the original run reports `step.undone`, never `step.undo_failed`; a read-back ending unknown reports `step.undo_failed` once |
| TA-V17 | A cancel while a pass holds the lock: the response is `pending` at once, with a held read `running`; the pass finishes it; the run view then reports `completed_read`, a failed read `failed_read`, and a disputed write `disputed` |
| TA-V18 | A cancel registered while the pass is admitting its **last** approval request, and while it is starting its **last** attempt, each followed by no further `advance`: the pass's release finishes the cancel. A cancel registered just before the pass's `_finish`: the run ends `cancelled`, every step reported by its state; and just after: `already_finished`. A pass that ends waiting for read-back. An `advance` that fails to take the run lock releases nothing |
| TA-V19 | A cancel with a step left executing: within the lease, `pending`; past it, the step is taken over and the maintenance sweep finishes the cancel with no further `advance`. A write whose read-back ends unknown after its deadline stays `uncertain` in the final view. A settings run cancelled with a crash at each finishing boundary (before the approvals are closed, before the run becomes terminal, before the completion hook, before `finalized_at`), then a restart and the sweep: the approval can't be decided at any point, the proposal ends `rejected`, the run ends finished |

A migration test runs 0019 over a database holding equal-timestamp requests on finished steps
and on waiting ones, for each tie in D3's table, **with both orders of the UUIDs**: the outcome
is the same either way, `request_seq` can't be changed afterwards, and recovery after the
migration (including a step with an unresolved write intent) never sends under a tied
approval.

Unit tests cover the check's precedence table, the voiding trigger, `request_seq` numbering and
its race, `reached_target` on every path that closes an attempt, generation-0 identities matching today's in all five components, the reapproval floor
in the engine, and `require_approved` against `state_for`.

### D10. The threat model

New rows, each pointing at its scenarios:

- **A revocation that hasn't reached the run:** closed at the next write attempt for ordinary
  work, at commit for governed changes (TA-R*, A*, T3, T4, I2, P1, P2, V4, V5, V8).
- **A voided or superseded approval used again:** closed (TA-V1, V2).
- **A reapproval that loses a human or sends twice:** closed (TA-V6, V7).
- **A recovered step sent twice, or a governed change applied by a stalled worker:** closed by
  the recorded non-dispatch mark and the fence inside the apply (TA-V14, V15).
- **The window that remains:** from the dispatch check to the target's acceptance for ordinary
  work, as M22 names its own. None for governed changes, which are checked under the lock.
- **A stop that doesn't stop:** closed at the next admission; an admitted invocation finishes
  (TA-C3, C4, V11–V13, V17–V19).

T73 and T74 move from pointing at the record to pointing at these.

## 6. What changes, if approved

- `src/gawe/core/`: the authority check and its reader; `require_approved`, `latest_request`
  and `state_for` on `request_seq`; voiding; the single operation identity and its users
  (executor, verification, undo, expiry); the reapproval floor in the policy engine; the new
  codes and result states; re-admission of an intent with no possible send.
- `src/gawe/engine/orchestrator.py`: the invalidation path, the run ending, the cancel gate and
  its admissions, finishing a registered cancel in `advance`, approvals closed before a run
  becomes terminal, and `finalized_at`.
- `src/gawe/engine/recovery.py` and the maintenance sweep: advancing runs with a registered
  cancel, finishing terminal runs without `finalized_at`, and recovering intents (D2, D6).
- `src/gawe/api/undo.py`: undo settlement deferred to the restore's read-back.
- `src/gawe/db/`: settings activation under the tenant lock with its checks; governed
  read-backs under the lock; the stores for the new columns and the advisory gate.
- `migrations/`: 0019 (approval order and the ambiguous-tie voiding, voiding and its trigger,
  `executions.reached_target` and `executions.retryable`, the step generation, the cancel
  request, `runs.finalized_at`, `apply_people_change` with the proposer check and the intent
  fence).
- `src/gawe/api/`: the cancel response's `cancel` block (additive); the trace's generations.
- `ui/`: a voided approval and its reason in a step's history, with the step shown as asking
  again; a cancel's per-step outcome.
- Tests and docs as in D8–D10; the roadmap's M39 row.

## 7. Expected changes to existing numbers

- **M38's catalogue:** 15 rows change their expected outcome, as the record lists; 10 controls
  and 5 accepted rows don't.
- **Existing tests:** tests that cancel while a step is executing expect `RunBusyError` today;
  they change to a registered cancel: `pending` while the step's worker may be alive (the
  existing crash test, which doesn't move the clock), then `cancelled` once the lease has passed
  and the abandoned step is taken over. Governed read-back tests that expect `disagreement` for a
  change still proposed change to `not_applied`. The plan lists any test that relies on an older
  approved request after a newer one.
- **Benchmarks:** all seven expected identical. Generation-0 identities are unchanged, and only
  refusals are audited.
- **Schema checks:** new checks for the 0019 triggers, the `request_seq` index and the
  function's grants.

## 8. Limits

- The window from the dispatch check to the target's acceptance stays. A role removed while a
  send is in flight doesn't stop that send.
- The check reads people from GAWE's own database. A person disabled at the identity provider
  but not yet in GAWE isn't seen until GAWE is told.
- The cancel gate serializes admissions in one run with a cancel; it adds a short lock to each
  admission. Two processes would share it, but M39 tests one.
- `reached_target = false` trusts a tool's declared `ToolPreDispatchError`. A tool that raises
  it after the target accepted would break the proof; that is the tool's contract, as today.
- `governed_not_applied` is a conservative end: after a crash GAWE knows the change wasn't
  applied but not why, so it fails rather than guessing.

## 9. Owner's answers (revision 1's questions)

1. **An unreadable person ends the run.** Earlier sends keep reconciling, and if the refusal
   can't be recorded because the database is failing, recovery re-admits and checks again
   (D2).
2. **Fresh decisions under current rules**, always ending in a human approval, and separate from
   recipient-change reapproval (D4).
3. **UI: both additions,** so a person can see why a step is asking again and what a cancel
   stopped (section 6).

No open questions in this revision.

## Changes from revision 1

The owner reviewed revision 1 on 2026-12-13 and found five gaps, reproducing two of them.

1. **Reapproval could produce the wrong decision (high).** Reusing `reapproval_required` put
   the recipient flag into an email action, so `changed-recipients-need-legal` matched and,
   with TA-S2's finance rule, the decision became `deny`. Invalidation now has its own path
   with its own marker (D4), and a fresh decision that would `allow` is floored to a human
   approval from the voided approval's role.
2. **The generation affected more than the intent (high).** Executor, verification
   continuation, undo, grant expiry and trace each derived identity separately. The generation
   is now part of one operation identity used by all five (D5), and TA-V6 covers a reversible
   CRM write, an IT grant through expiry and two successive invalidations.
3. **Cancellation still raced (high).** A check before work left "check clear, cancel commits,
   attempt starts" possible. Registration and admission now share a reader-writer gate per run
   (D7); admission covers steps, approval requests, attempts and read retries; the response
   tells confirmed, uncertain, not sent and stopped apart; the harness gains
   `stop.registered`.
4. **"Latest" had no deterministic order (high).** Equal timestamps let `state_for` keep an
   older approval. `request_seq` is now the only order, in dispatch, history, the trace and the
   SQL checks (D3), and TA-V2 has equal-timestamp cases.
5. **Governed refusal and recovery needed a transaction contract (medium).** D6 now says what
   is recorded after a rolled-back apply, how `approver_lost` resolves to asking again, and how
   recovery proves "not applied" under the tenant lock after a crash. TA-V8 removes authority
   between D1 and the commit, so the early check can't hide a missing late one.

The three questions are answered (section 9). D2 is new: the proof of non-dispatch, and
re-admission when a refusal can't be recorded.

## Changes from revision 2

The owner reviewed revision 2 on 2026-12-13, reproduced the two recovery failures against the
current code, and found three more gaps.

1. **Non-dispatch proof was inferred, not recorded (high).** An attempt's record couldn't tell a
   pre-dispatch rejection from a failure after acceptance. D2 now adds
   `executions.reached_target`, written when the attempt closes, with `null` (legacy rows
   included) meaning reconcile only. Re-admission keeps the retry budget, approval expiry,
   dispatch deadline and cancel. TA-V14 covers both cases.
2. **The tenant lock didn't prove an earlier worker had finished (high).** A worker paused before
   the lock could apply after recovery read `proposed`. D6 now fences the apply inside its own
   transaction on the intent's owner, generation and result, and recovery takes the intent over
   before reading. TA-V15 covers the stalled worker beside TA-V9's crash.
3. **The migration's order was ambiguous for old ties (medium).** D3 voids approvals in an
   ambiguous tie on a step still waiting, makes `request_seq` immutable, and tests the
   migration.
4. **The cancel response was incomplete (medium).** `cancel` no longer blocks on the run lock;
   the pass finishes a registered cancel. The response adds `completed_read` and `disputed`, so
   every step maps to exactly one state. TA-V17.
5. **Two generation details (medium).** Undo looks its record up by the current operation key,
   restores carry the generation in their reversal key (TA-V16), and recovery records the
   missing audit event of an earlier generation's intent after the step has moved on.
6. **M38's evidence wasn't fully frozen (minor).** The rendered block is now frozen with a
   checksum, and the frozen data includes dispositions and test names (D8).

## Changes from revision 3

The owner reviewed revision 3 on 2026-12-13 and found three blockers and three smaller gaps,
reproducing the first.

1. **The proof allowed retrying permanent failures (high).** A permanent and a retryable
   pre-dispatch failure closed identically. D2 now records `retryable` with the attempt, settles
   a permanent failure on the intent before closing its attempt, and lets recorded refusal
   evidence win over re-admission. TA-V14 covers both failures.
2. **A worker that lost ownership could settle the intent (high).** D2 now says only the owner
   settles, conditional on its lease and the intent's revision; a lease conflict or
   `dispatch_fenced` exits without writing. D6's fence also checks lease expiry and the dispatch
   deadline by the worker's clock, and D6 says how `not_applied` becomes the attempt's durable
   `reached_target = false`. TA-V15 checks the loser can't overwrite the winner.
3. **A cancel could stay pending forever (high).** A pass can end without another admission.
   D7 now checks for a registered cancel on every exit from `advance`, holding the cancel gate
   across the check and the release of the run lock, so registration and release can't miss
   each other. TA-V18 covers the last approval, the last attempt, completion and read-back,
   with no further `advance`.
4. **An admitted read had no state (medium).** D7 adds `running` and `failed_read`, and says
   the response is a snapshot while the run view is updated.
5. **Mixed legacy ties depended on UUID order (medium).** D3 fixes the order inside a tie by
   decision (approved, pending, rejected), with a table of outcomes, and the migration test runs
   both UUID orders through recovery.
6. **Immediate people changes have no intent (medium).** D6 fences only run-backed changes;
   immediate removals and disables apply as before. TA-V15 checks they still do.

## Changes from revision 4

The owner reviewed revision 4 on 2026-12-13 and found three blockers in D6 and D7 and three
smaller gaps, reproducing the first two and the uncertain state.

1. **D6 wrote a terminal result twice (high).** An intent's result can't change once written.
   Recovery now writes `not_applied` as evidence without a result, runs the checks, then writes
   the result once. TA-V9 adds a crash between the evidence and the result.
2. **The fence could use a stale time (high).** A worker can wait on the tenant lock past its
   lease. The fence now reads the time inside the transaction, after both locks are held.
   TA-V15 adds a worker that resumes expired with no takeover.
3. **A cancel could lose to completion (high).** Completion committed under the run lock but
   outside the gate. Every terminal transition now takes the gate and ends the run `cancelled`
   if a cancel is registered; only an `advance` that took the run lock runs the release.
   TA-V18 covers both orders around `_finish`.
4. **`uncertain` can be final (medium).** A read-back that ends unknown stays `uncertain` in the
   final view.
5. **A step left executing (medium).** D7 now tells a live worker from an abandoned execution by
   the existing lease rule, and the maintenance sweep finishes a registered cancel when no one
   advances the run. Section 7 says how the existing crash test changes. TA-V19.
6. **The snapshot in the harness (minor).** TA-C3 and V17 wait for `stop.returned` before
   releasing the held read.

## Changes from revision 5

The owner reviewed revision 5 on 2026-12-13, reproduced two integration gaps, and asked for two
clarifications. The owner judged that these need no further full design review before planning.

1. **A cancelled undo could misreport a successful restore (high).** `UndoRuns.finished`
   settled the undo record when the run ended, before the restore's read-back. Settlement now
   waits for the restore's intent to have a result, and the read-back that settles it records
   `step.undone` or `step.undo_failed` once (D5). TA-V16 adds a cancel during read-back with a
   late agreement.
2. **Bookkeeping after a run ends wasn't recoverable (medium).** Approvals are now closed before
   the run becomes terminal, an approval of a terminal run can't be decided, and
   `runs.finalized_at` marks a run finished only after its completion hook. The maintenance
   sweep and startup recovery finish terminal runs without it (D7). TA-V19 adds a crash at each
   finishing boundary.
3. **Clarifications.** D6's recovery outcomes include `authority_unreadable`; section 6 lists
   the sweep and recovery changes, undo settlement, `executions.retryable` and
   `runs.finalized_at`.
