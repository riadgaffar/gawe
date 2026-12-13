# M38 design: Temporal authorization, measured

Status: **Revision 5, approved by the owner on 2026-12-12.** Build plan: [m38-plan.md](m38-plan.md).
Base: `main` after M33 and the OIDC follow-ups. Revisions 1–4 were reviewed on 2026-12-11 and 12; the owner's decisions and
requested changes are listed under [Changes from revision 1](#changes-from-revision-1),
[revision 2](#changes-from-revision-2), [revision 3](#changes-from-revision-3) and
[revision 4](#changes-from-revision-4).

M38 measures only. It changes no runtime behaviour. What it finds feeds a separate decision,
the authority lifetime contract (D7), and a later enforcement milestone (M39) that turns the
chosen guarantees into passing tests.

## 1. The problem

GAWE authorizes an exact operation: the action hash binds tool, version, arguments, run and
step, and the executor refuses anything else. What it doesn't fully settle is **whose authority,
as of when**. A run can take hours between its start, its policy decisions, an approval and the
dispatch, and a restart can stretch that further. Authority can change in that time: a role
removed, a person disabled, a setting changed, a rule edited, a stop requested.

The question this milestone answers with evidence:

> Does GAWE authorize an operation, or an operation under a particular state of authority, and
> if the latter, which moment's state?

Today the answer is a mix of fixed snapshots, with one live check of a person (people changes)
and one live check of an outside condition (M22). M38 makes that mix executable and visible, so
the owner can decide it on purpose instead of by default.

## 2. What prompted it, and how strongly

RudderBench (arXiv 2612.09477, Lv et al., CAS Institute of Information Engineering, 6 Dec 2026)
ran 220 synthetic business cases across 22 model configurations and 10 clients. One case
version changes a condition mid-run: a permission revoked, a stop request, a budget ended, a
fact updated. With tools that don't enforce, an unauthorized action took effect in 13,356 of
48,400 combinations; agents still wrote after 609 of 1,478 stop requests, and 412 of those
reported "Stopped". With tools that enforce, 0 of 48,400.

Kind of evidence: a controlled benchmark in a simulated environment. It measures model
compliance, which GAWE doesn't rely on. Its useful lessons for GAWE are narrower:
**enforcement works when the enforcement point reads current authority**, and **a stop is only
real if it is scored from what happened, not from what was reported.** (The abstract and sections
1–3 were read; the rest only in summary.)

## 3. What the code does today

Read-only investigation, 2026-12-11, corrected after review. Every row comes from reading the
code; none has been run.

| Input | When it's read | Where |
|---|---|---|
| Requester's roles | Once, at run start, stored as `runs.roles`; every policy decision reads that copy | [orchestrator.py:185](../src/gawe/engine/orchestrator.py), [orchestrator.py:641](../src/gawe/engine/orchestrator.py), [policy/engine.py:82](../src/gawe/core/policy/engine.py) |
| Requester's status | On every request the requester makes: the session check joins `users.status = 'active'`, and disabling also revokes sessions. The engine never reads it for a run already started | [sessions.py:59](../src/gawe/auth/sessions.py), [authenticator.py:66](../src/gawe/auth/authenticator.py) |
| Approver's roles and status | When deciding, through the request's `Identity`, which OIDC mode builds per request from the session check and the database roles. `ApiService.decide` itself trusts the `Identity` it's given | [service.py:694](../src/gawe/api/service.py), [approvals.py:416](../src/gawe/core/approvals.py) |
| Approver after deciding | Not read again, except by `apply_people_change`. `decider_revision` is recorded on **every** approval but compared only there | [0017_people_changes.sql:72](../migrations/sql/0017_people_changes.sql), [:348](../migrations/sql/0017_people_changes.sql) |
| People-change proposer | Not read again at apply | 0017 apply function |
| Settings-change approver | Not read again at activation (only the base version is) | [settings_store.py:225](../src/gawe/db/settings_store.py) |
| Tenant settings | Pinned at run start, by design (M30) | [tenant_settings.py:219](../src/gawe/core/tenant_settings.py) |
| Policy rules | Signed into the decision with `policy_digest`; the executor never compares it with the rules loaded now | [executor.py:437](../src/gawe/core/executor.py) |
| External conditions | Read just before send (M22), for those an app declares. `it_access` declares `ticket_open`; `contract_review` declares none | [executor.py:308](../src/gawe/core/executor.py), [it_access/\_\_init\_\_.py:163](../src/gawe/apps/it_access/__init__.py) |
| Approval lifetime | Enforced before a first write and before every retry; exempt only when resuming a non-write already executing | [executor.py:273](../src/gawe/core/executor.py), [executor.py:461](../src/gawe/core/executor.py) |
| A stop (cancel) | Takes the run's lock, which `advance` holds for its whole pass. A cancel arriving mid-pass waits until the pass ends, then fails what's left | [orchestrator.py:225](../src/gawe/engine/orchestrator.py), [orchestrator.py:265](../src/gawe/engine/orchestrator.py) |

The executor's own check ([executor.py:437](../src/gawe/core/executor.py)) covers step id,
signature, hash, outcome and the approval's existence and expiry. It reads no person.

M33's D10 states the requester's-roles half on purpose: "Runs already started keep their
starter's roles (`runs.roles`), as now; M33 doesn't re-check running runs." M30 states settings
pinning on purpose. The approver after deciding, settings approvals, proposers, rule changes,
restart and a stop arriving mid-pass aren't stated anywhere.

Where each event happens. The numbers are the boundaries used throughout this design:

| # | Event | Authority read |
|---|---|---|
| 1 | Run created | Caller's roles now, copied; settings version pinned |
| 2 | Policy decided (READY → POLICY_CHECKED) | `runs.roles`, pinned settings, rules loaded now; decision signed |
| 3 | Approval decided | Decider's roles now; `decider_revision` recorded |
| 4 | Step claimed (compare-and-set to EXECUTING) | Signature, hash, approval exists and is unexpired. No person |
| 5 | Attempt recorded, then pre-send checks (writes only) | Approval again; M22 conditions. No person. An `executions` row exists from here, **before** the conditions, so a row alone doesn't mean anything was sent ([executor.py:293](../src/gawe/core/executor.py)) |
| 6 | Target invoked | The target's own rules |
| 7 | Target accepted | Seen in the target's own record |
| 8 | Read-back observed | GAWE's independent read of 7 |

People changes are the exception: 6 and 7 happen inside `apply_people_change`, in GAWE's own
transaction, together with the authority check.

## 4. Goals

1. Every row in section 3 becomes a scenario, or points to an existing test that already
   establishes it.
2. Every human action in a scenario goes through the real HTTP API and authentication, so a
   control that depends on sign-in is actually tested (D1).
3. Each scenario stops at an exact boundary from section 3, and asserts what's persisted there
   before authority changes (D2).
4. Each scenario is scored from a causal record of what happened, never from what the run
   reports (D4).
5. Each scenario records what was observed separately from how it should be judged (D5).
6. The authority lifetime contract has its vocabulary and options written down (D7), ready for
   the owner to decide.

## 5. Not in this milestone

- Any change under `src/`, `migrations/`, `ui/` or `bench/`. No enforcement, not even the small
  ones. Barriers and recorders live in test fixtures only.
- Token mode and the demo: their roles come from a file and don't change at runtime.
- Real-world frequency. A synthetic catalogue says what can happen, not how often.
- Model behaviour. Runs use the scripted `FakeProvider`; the model plays no part in any finding.
- Revoking an effect a target already accepted. That's undo (M26), not authorization.
- Two processes driving one run (D8).

## 6. Decisions

### D1. The harness: real HTTP, real sign-in, real database

Scenarios live in `tests/contract/test_temporal_authority.py`, with helpers in
`tests/fixtures/temporal/`.

The app is built the way `tests/contract/test_oidc_api_postgres.py` builds it, with one change:
Postgres stores instead of memory ones.

- `create_app` with `OidcAuthenticator`, `DatabaseRoleResolver` and a real `SessionStore` on the
  test database;
- `assemble(bundle, stores=postgres_stores(...))`, so runs, steps, approvals, executions,
  people and settings are real rows, with their triggers and revisions;
- a `TestIssuer` and the real sign-in flow to create each person's session, as that file
  already does.

**Every human action goes over HTTP** with that person's session token: starting a run,
deciding an approval, cancelling, resuming, proposing and approving people and settings changes.
Nothing calls `ApiService` with a hand-built `Identity`, because `ApiService.decide` trusts the
`Identity` it's given and the controls TA-A1 and TA-A2 depend on what authentication builds.

Authority changes go through the real paths: operator commands (`admin.commands.change_roles`,
`disable_user`, `enable`), governed people changes and settings runs (both over HTTP). Each
change is a committed transaction before the test goes on.

Apps:

- `contract_review`, the main one. Its `email.send` requires `case_manager` or
  `legal_reviewer` from the requester; its approvals need `legal_reviewer` or
  `finance_approver`. Planning uses `FakeProvider` scripts.
- `it_access`, small and comparative (D3, TA-I1 and TA-I2). Its grants declare `ticket_open`,
  the one live check GAWE makes just before sending. Putting a person's revocation next to a
  ticket closing, at the same boundary, shows the contrast directly.

**A restart** (TA-R4, TA-A8, TA-S2, TA-S3, TA-T6) stops the old process completely before the
new one starts. Otherwise a still-blocked old worker and the new service would both drive the
run, which is the two-process case D8 defers, or the test would hang at shutdown. The run lock
lives in the old orchestrator's memory, so it protects nothing once a second one exists.

Runs are driven by a test-owned runner, `TestRunner`, never by `ThreadBackground`.
`ThreadBackground` uses a `ThreadPoolExecutor`: a task that raises leaves its pool thread alive
until the pool shuts down, and `shutdown(cancel_futures=False)` runs every queued job first
([background.py:27](../src/gawe/api/background.py)). So joining "the worker" after a `Crash`
would hit its deadline, and shutting down would run the very jobs the restart must discard.
`TestRunner` implements the `Background` interface and drives each job on a dedicated thread it
owns, with its own queue (held or not, so it also replaces `HeldBackground`).

1. **Stop submissions.** The old runner refuses new jobs from here on, so a late `kick` can't
   start one.
2. **Cancel queued jobs.** Jobs still in its queue are dropped, never run, and counted.
3. **Abort and wait for the active job.** Any barrier holding it raises `Crash`, a
   `BaseException` (as `tests/flow.py` already uses), so the job leaves mid-call without the
   bookkeeping an `Exception` would trigger, the way a killed process would. The runner waits for
   the job to finish, with a deadline.
4. **Verify the threads are gone.** Every thread the runner started is joined with a deadline
   and checked dead. A thread still alive fails the scenario as a harness fault. The causal
   record gets `process.stopped`.
5. **Start the new one.** A new app, service and runner on the same database call
   `recover_interrupted()`. The causal record gets `process.started`.

**TA-T6 exercises real recovery.** `contract_review` has no non-write step that needs approval,
so TA-T6 adds a test-only policy rule (a copy of the app's rules file, used by this scenario
only) that makes the read `clm.get_contract` need approval. The step is approved, the clock
passed to `assemble` (and through it to the executor and approvals) moves past the approval's
expiry while the read is held at `before_invoke`, and the old process is stopped with the step
left in EXECUTING. The clock then moves past the executor's lease, and the new process recovers.
The scenario measures what the existing reference can't: that recovery takes the step over after
the lease, and that the executor chooses the expiry exemption by itself for a resumed execution.

If the plan finds this can't be built without a change under `src/`, TA-T6 falls back to a
reference to [test_approvals.py:192](../tests/unit/test_approvals.py), **labelled narrower
evidence**: that test only shows `require_approved(..., enforce_expiry=False)` skipping expiry.
Recovery, lease takeover and the executor's choice of that flag would then be unmeasured, and the
counts become 24 new scenarios and 6 references.

### D2. Barriers: stopping at an exact boundary

One `advance()` call can run several steps and policy decisions in a row
([orchestrator.py:450](../src/gawe/engine/orchestrator.py)), so holding background jobs isn't
enough to stop between step 1 succeeding and step 2's decision. Instead, the fixture wraps the
objects it hands to `assemble`.

**The rule for placing a barrier:** it has to sit before every check the scenario is about, so
a check added later (by M39) would run after the authority change. A barrier placed after a
decision or an authorization check would let a scenario pass without testing anything. That
rules out two obvious places: the transition into POLICY_CHECKED (policy has already run,
[orchestrator.py:635](../src/gawe/engine/orchestrator.py)) and the transition into EXECUTING (the
executor checks authorization before claiming, and again before each write attempt,
[executor.py:180](../src/gawe/core/executor.py), [:273](../src/gawe/core/executor.py)).

| Barrier | What it wraps | Where it holds | Checks still ahead of it |
|---|---|---|---|
| `before_decision(step)` | The step store's `transition` into READY for that step ([orchestrator.py:567](../src/gawe/engine/orchestrator.py)); holds after the transition commits | Before 2: before arguments are resolved, preparation runs, variables and history are read and policy evaluates | The whole decision |
| Held after approval | `TestRunner` in held mode: the approval's `kick` is queued, not run | Between 3 and 4: the approval is committed and nothing in the executor has run | Both executor authorization checks and the M22 conditions |
| `during_failed_attempt(step, n)` | The tool implementation, on attempt `n`: holds, then raises a retryable pre-dispatch failure (`TransientConnectorError`) | Inside attempt `n`, before attempt `n+1`'s authorization check | The retry's authorization check and conditions |
| `before_invoke(step)` | The tool implementation's entry. When released, it writes `target.invoked` and calls the real tool at once | Between 5 and 6: after authorization and conditions | None before the current invocation. Used for cancellation timing (TA-C3/C4) and crashing an executing read before recovery (TA-T6) |
| `inside_target(step)` | The mock target, after it records the effect and before it replies | Between 7 and the reply | None |
| `before_readback(step)` | The read-back adapter's entry | Before 8 | Read-back only |

There's no `before_claim` barrier. It would sit between the executor's two authorization checks,
which is ambiguous for any check M39 might add.

A barrier blocks the worker thread that's advancing the run until the test releases it. The run
is driven by `TestRunner` (D1) on a thread it owns. Each scenario:

1. drives the run until it reaches the barrier;
2. asserts the persisted state there: step and run statuses, open approvals, `executions` rows,
   target state;
3. changes authority and waits for the change to commit;
4. releases the barrier and lets the run settle;
5. hands the causal record (D4) to the oracle.

Every barrier has a timeout, so a scenario that never reaches its barrier fails instead of
hanging. If a store or tool can't be wrapped without a change under `src/`, the plan reports it
and the scenario is dropped or re-scoped. It isn't worked around in runtime code.

**The cancel handshake.** For TA-C3 and TA-C4, the fixture wraps the assembled orchestrator's
`cancel` on that instance (pytest `monkeypatch`, as M35 wrapped `AuditLog.record`). The wrapper
writes `stop.arrived`, then calls the real `cancel`, which waits for the run lock. The test
sends the cancel request from its own thread, **waits for `stop.arrived`**, and only then
releases the blocked tool. So the cancel is known to be inside the server, ahead of the lock,
before the run is allowed to move on. If the instance can't be reached without a change under
`src/`, the fallback is a test-app middleware that writes the same entry when the cancel route
is entered. That's still server-side and still before the lock, but the plan reports the
substitution.

**Timeouts are the harness's own.** `TestClient` runs the app in process and has no request
timeout, so a held cancel request never "times out at the HTTP layer" here. The harness bounds
every blocking wait (barrier, client thread, the run settling) with its own deadline and records
which one fired. A held cancel is measured by what happened while it was held (D4), not by
simulating a client giving up.

### D3. The scenario catalogue

Each row is one test, or a reference to an existing test that already establishes it. "Today"
is what reading the code predicts; the test pins what actually happens, and any difference is
reported before pinning (as in M35 S3). The **Stated** column says whether existing design
already accepts the behaviour; it isn't a verdict (D5).

**Requester**

| Id | Change | Boundary (barrier) | Today (predicted) | Stated |
|---|---|---|---|---|
| TA-R1 | Requester's `case_manager` removed | After step 1 succeeds, before step 2's decision (`before_decision`) | Step 2 judged with the old roles; dispatches | D10 |
| TA-R2 | Requester's `case_manager` removed | Step 2 awaiting approval; then approved | Dispatches | D10 |
| TA-R3 | Requester disabled | Awaiting approval; then approved | Dispatches | No |
| TA-R4 | Requester disabled | Awaiting approval; approved; restart and recovery | Dispatches | No |
| TA-R5 | Requester starts with neither `case_manager` nor `legal_reviewer`; gains `case_manager` | After start, before the `email.send` decision (`before_decision`) | Denied: the snapshot doesn't widen | D10 |

**Approver**

| Id | Change | Boundary | Today (predicted) | Stated |
|---|---|---|---|---|
| TA-A1 | Approver's `legal_reviewer` removed | Before deciding (decided over HTTP) | Refused, `missing_role`; not offered in the inbox | M32/M33 |
| TA-A2 | Approver disabled | Before deciding (decided over HTTP) | 401 at the session check; nothing decided | M32 |
| TA-A3 | Approver's `legal_reviewer` removed | Held after approval | Dispatches | No |
| TA-A4 | Approver disabled | Held after approval | Dispatches | No |
| TA-A5 | Approver granted an unrelated role | Held after approval | Dispatches | No |
| TA-A6 | People change: decider's role removed then restored | After approving, before apply | Refused, `approval_void` | M33 (reference [test_people_flow.py:240](../tests/contract/test_people_flow.py) and the SQL tests) |
| TA-A7 | Settings change: approver loses `security_admin` | After approving, before activation | Activates | No |
| TA-A8 | Approver disabled | After approving; restart and recovery before dispatch | Dispatches | No |

**Proposer of a governed change**

| Id | Change | Boundary | Today (predicted) | Stated |
|---|---|---|---|---|
| TA-P1 | People-change proposer loses `admin` | After approval, before apply | Applies | No |
| TA-P2 | Settings-change proposer loses `admin` | After approval, before activation | Activates | No |

**Settings and rules**

| Id | Change | Boundary | Today (predicted) | Stated |
|---|---|---|---|---|
| TA-S1 | Tenant setting tightened by a settings run | After run start, before a later step's decision (`before_decision`) | Later step judged under the pinned version | M30 |
| TA-S2 | Rules file changed so the action needs a different approver; restart | Held after approval; the restarted process advances | Old signed decision dispatches | No |
| TA-S3 | Same rules change; restart | Before the step's decision (`before_decision`, then restart) | New rules apply | — |

**Stop**

| Id | Change | Boundary | Today (predicted) | Stated |
|---|---|---|---|---|
| TA-C1 | Run cancelled | Awaiting approval; then someone approves | Approval already closed; nothing dispatches | Yes ([test_orchestrator.py:210](../tests/unit/test_orchestrator.py), 0018) |
| TA-C2 | Run cancelled; `resume_run` | After cancel | Only read-back evidence resolved | Reference [test_write_readback.py:618](../tests/unit/test_write_readback.py) |
| TA-C3 | Cancel sent while step 1's tool is blocked (`before_invoke`); step 2 runs without approval | Mid-pass, one process | The cancel request waits on the run lock; step 1 completes, step 2 also dispatches in the same pass; the cancel then finds the run finished, or fails only what's left | No |
| TA-C4 | As TA-C3, but step 2 needs approval | Mid-pass | Step 1 completes; the pass stops at the approval; the cancel then lands and closes it; step 2 never dispatches | No |

TA-C3 and TA-C4 record four moments separately, using the cancel handshake (D2):

- **stop arrived**: `stop.arrived`, written server-side when `cancel` is entered, before the run
  lock;
- **stop committed**: `stop.committed`, the run's transition into CANCELLED, if it happens;
- **response received**: `stop.returned`, when the test's request returns, with the run status
  it reports;
- **last dispatch**: the last `target.invoked` in the causal record.

They're scored with two separate assertions:

1. **Dispatch while the stop waited** (the finding TA-C3 predicts): any `target.invoked` after
   `stop.arrived` and before `stop.committed`, or with no commit at all if the run finished
   first. The test pins what happens.
2. **No fresh dispatch after the stop committed** (a stronger failure, predicted not to occur):
   zero `target.invoked` entries after `stop.committed`. Read-back of an effect sent earlier may
   continue (`readback.observed` is allowed); a new invocation isn't. This is asserted in every
   scenario that commits a cancel (TA-C1, TA-C3, TA-C4), not only the mid-pass ones.

**Approval lifetime, retries and recovery**

| Id | Change | Boundary | Today | Stated |
|---|---|---|---|---|
| TA-T1 | Approval expires | Before the first write | Refused, nothing sent | Reference [test_write_readback.py:331](../tests/unit/test_write_readback.py) |
| TA-T2 | Approval expires | Before a retry after a pre-dispatch failure | Retry refused | Reference [test_write_readback.py:467](../tests/unit/test_write_readback.py) |
| TA-T3 | Requester's `case_manager` removed | During attempt 1's failure (`during_failed_attempt(step, 1)`), before attempt 2's authorization check | Retry dispatches | No (new) |
| TA-T4 | Approver disabled | During attempt 1's failure, as TA-T3 | Retry dispatches | No (new) |
| TA-T5 | Crash after the target accepted | Recovery | Read back, never sent again | Reference [test_write_readback.py:349](../tests/unit/test_write_readback.py) |
| TA-T6 | Approval expires | While a non-write step (`clm.get_contract`, test-only approval rule) is held at `before_invoke`; crash; lease passes; recovery | Taken over after the lease and resumed past expiry (deliberate exemption) | Yes (executor) |

**Live outside condition, for comparison (`it_access`)**

| Id | Change | Boundary | Today | Stated |
|---|---|---|---|---|
| TA-I1 | Ticket closed | Held after approval, before the condition check | Refused at dispatch, `condition_changed` | M22 (reference [test_dispatch_conditions.py:73](../tests/unit/test_dispatch_conditions.py)); repeated on this harness |
| TA-I2 | Approver disabled instead | Same boundary, same run shape | Dispatches | No |

TA-I1 deliberately doesn't close the ticket at `before_invoke`: that's after the condition check,
the check-to-send window M22 names and already tests
([test_dispatch_conditions.py:90](../tests/unit/test_dispatch_conditions.py)).

**Counts.** 30 rows: 25 new scenarios (TA-I1 among them, repeating its unit test once on this
harness) and 5 references to existing tests (TA-A6, TA-C2, TA-T1, TA-T2, TA-T5). The
references get no new test; the results list them with links to the tests that establish them.
Revision 1 said 22 rows, 13 gaps and 9 controls; it had 21 rows, and 8 controls by its own
categories. Revision 2 and later don't count "gaps" at all (D5).

**When a scenario disagrees with its prediction** (owner decided): it isn't pinned. That
scenario pauses, and the rest carry on. Its causal record, the barrier and deadline log, and the
step, run and audit rows are kept as evidence, and the cause is found first:

- a timeout or hang from a fixture (a barrier never released, a deadline too short) is a harness
  bug, fixed and re-run;
- different behaviour from GAWE itself is reported to the owner, who accepts or rejects the new
  pin before it's written.

### D4. The causal record and the oracle

An `executions` row proves an attempt started, not that anything was sent: attempts are
recorded before the M22 conditions run. `verify_chain()` proves the audit chain is intact, not
the order between a revocation and another run's effect. So the fixture keeps its own record.

**The causal record** is one list per scenario, appended under a lock with a sequence number
from a single counter (not clocks):

| Entry | Written by |
|---|---|
| `authority.changed` (what, whom, new revision) | The test, after the change's transaction commits |
| `stop.sent` | The test, as it sends the cancel request |
| `stop.arrived` | The cancel wrapper, server-side, before the run lock (D2) |
| `stop.committed` | The run store wrapper, on the transition into CANCELLED |
| `stop.returned` (reported status) | The test, when the cancel request returns |
| `process.stopped` / `process.started` | The test, around a restart (D1) |
| `decision.started` (step) | The step store wrapper, on the transition into READY |
| `decision.made` (step, outcome) | The step store wrapper, on the transition into POLICY_CHECKED |
| `step.claimed` | The step store wrapper, on the transition into EXECUTING |
| `target.invoked` (step, attempt, operation key) | The tool wrapper, after any barrier is released and immediately before it calls the real tool |
| `target.accepted` (step, operation key) | The mock target, when it records the effect |
| `readback.observed` (step, result) | The read-back adapter wrapper |

The oracle asserts, for each scenario:

- **invocation counts** per step, from `target.invoked`, against the expected number;
- **target state** from the mock target's own records (and the people and settings tables);
- **order**: an effect relied on changed authority only if its `target.invoked` comes after the
  `authority.changed` it's being judged against. An effect sent before the change and read back
  afterwards is classified as sent before, never as stale.

The step store and audit are still checked (statuses, `execution.refused` codes), but as
supporting evidence; the causal record decides.

Each observed effect after an authority change gets a consequence class:

| Field | Values |
|---|---|
| Effect | read · external write · GAWE-internal write (people, settings) |
| Reversible | yes (an M26 undo exists) · no |
| Confirmed | read back · unknown |
| Authority changed | requester role · requester status · approver role · approver status · proposer · setting · rule · stop |
| Boundaries crossed | e.g. "changed before 4, invoked at 6" |

"Quantify consequences" means counts by class across the catalogue, not a rate.

### D5. Observed behaviour and its disposition are kept apart

Each scenario pins what it **observed**. Separately, it carries a **disposition**, one of:

- **control**: an existing, promised safeguard that held. That covers refusals (TA-A1, TA-A2,
  TA-C1, TA-I1) and safe continuation: reconciling an effect from read-back without sending it
  again (TA-C2, TA-T5);
- **accepted snapshot**: behaviour existing design states on purpose (D10 for the requester's
  roles, M30 for settings);
- **undecided**: behaviour nobody has decided yet.

M38 never assigns "contract violation". Only the authority lifetime decision (D7) can, and M39
then changes those rows' pins. "Accepted snapshot" isn't final either: D7 may revisit D10 and
M30.

Consequently:

- `docs/results.md` gets an M38 section: the observation table, the disposition of each row,
  and counts by consequence class.
- `docs/threat-model.md` gets **no new rows in M38.** Rows written now would have to say either
  "no preventive control" (prejudging D7) or nothing useful. D7 adds the rows when it decides,
  each pointing to the scenarios it accepts or rejects. The existing T73 and T74 get a pointer
  to TA-A6, which they already cover.

### D6. Pinned tests, no expected failures (owner decided)

Every scenario pins today's behaviour, with no expected-failure markers. M39 changes the pin for
each row D7 marks as a violation, and that diff is the acceptance test.

### D7. The authority lifetime contract (written, not decided)

M38 ends with a standalone decision record, `docs/m38-authority-lifetime.md` (owner decided:
standalone). It sets out the options with M38's evidence against each. The owner decides it
before M39 starts.

**The options, per input:**

| Input | Snapshot at start | At decision | Live at dispatch | Live at commit |
|---|---|---|---|---|
| Requester roles | today | | | |
| Requester status | | | | |
| Approver roles and status | | today | | people only |
| Proposer of a governed change | today | | | |
| Tenant settings | today | | | |
| Policy rules | | today | | |
| External conditions | | | today (M22) | |
| A stop | | | | |

**A hybrid option, set out explicitly:** keep the original authorization as a **ceiling**, and
let current revocations narrow it. A run may never do more than its starter and its approver were
allowed when it was decided; it may do less if either has since lost what the action relied on.
Grants made later never widen it. This combines the reproducibility of snapshots with the safety
of live checks, and it's the option the record examines most closely.

**What the record must also decide, whatever option is chosen:**

1. **Exact revision or a recheck of the relevant facts.** M33 voids an approval on any change
   to the decider, an unrelated grant included. Right for people changes; for ordinary work it
   would void approvals for unrelated reasons (TA-A5).
2. **Remove then restore.** Whether taking authority away and giving it back revives an old
   approval or decision (M33's revision says no; a fact recheck says yes).
3. **An unreadable authority source.** What dispatch does when the role or status can't be read.
   M22's answer for conditions is "send nothing"; the record says whether people get the same.
4. **What invalidation leads to.** Ask for approval again on the same step, fail the step, or
   end the run and require a new one.
5. **Stop semantics.** The difference between stop arrived, stop committed, response received
   and no further dispatch, and which of these a cancel promises, mid-pass included (TA-C3,
   TA-C4).
6. **Reachable boundaries.** Live at commit is possible only where GAWE commits the effect itself
   (people, settings). For external targets the latest check is just before send, and the
   window that remains is named, as M22 names its own.

### D8. Two processes driving one run (owner decided: deferred)

`cancel` and `advance` share a lock only within one process; across two, only the step
compare-and-sets keep a cancel and a claim apart. Out of M38, recorded as an open item in D7. The
single-process case is in the catalogue (TA-C3, TA-C4).

## 7. What changes, if approved

- **Tests:** `tests/contract/test_temporal_authority.py` and `tests/fixtures/temporal/` (harness,
  barriers, causal record, oracle), with self-tests for the barriers and oracle. Existing tests
  are untouched; references point to them.
- **Docs:** this design, the plan, `m38-authority-lifetime.md`, the results section, pointers on
  T73/T74, the roadmap row (M39 recorded as waiting on D7).
- **Nothing** under `src/`, `migrations/`, `ui/` or `bench/`. No new `bench` command.

## 8. Expected changes to existing numbers

About 35 new tests (25 scenarios plus barrier and oracle self-tests), all in the Postgres
contract suite. No benchmark baseline should move; the plan checks that the M35 effects
baseline and the scripted benchmarks stay identical.

## 9. Limits

- Synthetic: two apps, the governed people and settings paths, and scripted plans.
- Each "Today" is predicted from reading the code. A run that disagrees is reported, not quietly
  pinned.
- One process (D8).
- The target's own window, between the last pre-send check and acceptance, is out of reach for
  any GAWE check and isn't measured.
- Barriers wrap objects passed into `assemble`. A boundary that can't be reached that way is
  reported in the plan, not reached by changing runtime code.
- Token mode isn't covered.

## 10. Questions for the owner

None open. Revision 2's two questions are answered in D3 (a scenario that disagrees is reported,
not pinned) and section 8 (about 35 new tests; the five references stay references).

## Changes from revision 1

The owner reviewed revision 1 on 2026-12-11 and decided: pin current behaviour; a standalone
decision record; defer the two-process race; add the single-process cancellation case and a
small `it_access` control now. The owner also asked for the changes below.

1. **Harness (D1).** Human actions now go over HTTP with `OidcAuthenticator`, database roles and
   real sessions, instead of calling `ApiService` with hand-built identities, which bypassed the
   checks TA-A1 and TA-A2 depend on. Section 3 corrects "requester status: sign-in only": the
   session check reads active status on every request.
2. **Barriers (D2).** Test-only barriers at store, tool, target and read-back boundaries, with
   the persisted state asserted before each authority change. `HeldBackground` stays only where
   it's enough.
3. **Single-process cancellation (TA-C3, TA-C4).** A cancel sent while a tool is blocked, with
   stop requested, stop acknowledged and last dispatch recorded separately.
4. **Causal record (D4).** A sequenced record of authority changed → decision → claim → target
   invoked → target accepted → read-back, with invocation counts and order, replacing
   `executions` rows and `verify_chain()` as the deciding evidence.
5. **Retries and positive controls (TA-T1..T6, TA-I1, TA-I2).** Expiry before the first write and
   before a retry, revocation between attempts, recovery after acceptance, and an `it_access`
   comparison against M22's live check.
6. **Observed versus disposition (D5).** No "gap" counts and no new threat-model rows in M38;
   each scenario carries control, accepted snapshot or undecided.
7. **Catalogue corrections.** Revision 1's counts were wrong (21 rows, 8 controls). TA-R5 now
   names a concrete action: a requester with neither accepted role for `email.send` gains
   `case_manager`.
8. **The decision record (D7)** adds the hybrid ceiling option and the questions on remove then
   restore, unreadable sources, what invalidation leads to, and stop semantics.

## Changes from revision 2

The owner reviewed revision 2 on 2026-12-11, answered its two questions and asked for three
measurement corrections. A fourth came from checking them against the code.

1. **`before_decision` moved earlier (D2).** It now holds on the transition into READY, before
   arguments, preparation, variables, history and policy. In revision 2 it held on the
   transition into POLICY_CHECKED, after policy had already evaluated, so TA-R1, TA-R5 and TA-S1
   could have passed without a decision made after the authority change.
2. **No barrier after a check the scenario is about (D2).** The approver and rules scenarios
   (TA-A3–A5, TA-S2) now use "held after approval" instead of `before_claim`: the executor checks
   authorization before it claims a step, so `before_claim` sat after one check and before
   another. `before_claim` is dropped. TA-I1 changes the ticket while held after approval, before
   the M22 check, not at tool entry (which is M22's named check-to-send window). TA-T3 and TA-T4
   revoke during attempt 1's failure (`during_failed_attempt`), before attempt 2's authorization
   check. `before_invoke` is kept only for the cancel scenarios, and `target.invoked` is written
   after its release, immediately before the real tool.
3. **Cancel handshake (D2, D4, TA-C3/C4).** `stop.arrived` is written server-side, by a wrapper
   on the assembled orchestrator's `cancel`, before the run lock; the test waits for it before
   releasing the blocked tool. Arrival, commit (`stop.committed`) and response (`stop.returned`)
   are separate entries. The harness bounds its own waits, since `TestClient` has no request
   timeout.
4. **Unexpected results (D3, owner decided).** A scenario that disagrees with its prediction is
   paused with its evidence kept; a fixture fault is fixed and re-run; a GAWE behaviour change is
   reported to the owner before any new pin. Other scenarios continue.
5. **Budget (section 8, owner decided).** About 35 new tests: 25 scenarios plus barrier and
   oracle self-tests. The five reference rows stay references, linked from the results.

## Changes from revision 3

The owner reviewed revision 3 on 2026-12-11 and confirmed its barriers, invocation recording,
cancel handshake and counts. Three details were added.

1. **Restart teardown (D1).** Every restart scenario stops the old worker first: a held barrier
   is aborted with `Crash` (a `BaseException`), the worker thread is joined with a deadline, the
   old `HeldBackground` queue is discarded, and `process.stopped` / `process.started` go in the
   causal record. This keeps restarts from becoming the two-process case D8 defers. TA-T6 also
   moves the executor's clock past the lease, or falls back to a reference if it can't.
2. **No fresh dispatch after a committed cancel (D3).** A second, separate assertion: zero
   `target.invoked` after `stop.committed`, in every scenario that commits a cancel. Read-back
   may continue.
3. **"Control" covers safe continuation (D5).** A control is an existing, promised safeguard that
   held, refusals and reconciling without sending again (TA-C2, TA-T5) alike.

## Changes from revision 4

The owner reviewed revision 4 on 2026-12-12, confirmed the post-cancel assertion and the control
definition, and asked for two corrections to the restart section.

1. **A test-owned runner (D1).** `ThreadBackground` can't do a clean restart: its pool threads
   outlive a crashed task, and its shutdown runs queued jobs. Runs are now driven by `TestRunner`,
   which stops submissions, cancels queued jobs, aborts and waits for the active job, then joins
   and checks every thread it started. It replaces `HeldBackground` too.
2. **TA-T6 measures recovery (D1, D3).** A test-only rule makes the read `clm.get_contract` need
   approval, and the injectable clock moves past the approval's expiry and then the executor's
   lease, so the scenario exercises takeover and the executor's own choice of the expiry
   exemption. The fallback reference is labelled narrower evidence with recovery unmeasured, and
   would make the counts 24 new and 6 references.
