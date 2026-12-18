# M38 build plan

Status: **Approved by the owner on 2026-12-12; S1–S6 built; the decision record decided by the owner on 2026-12-13.** It implements D1–D8 in
[m38-design.md](m38-design.md), revision 5, approved by the owner on 2026-12-12. M38 measures only: it changes nothing under `src/`, `migrations/`, `ui/` or `bench/`.
No paid model calls; plans come from the scripted `FakeProvider`.

## Settled in planning

Routine details, checked against the code. None changes an approved decision.

- **Every hook the design needs is reachable from tests, so no runtime change is needed.**
  - `Stores` is a dataclass ([wiring.py:357](../src/gawe/api/wiring.py)). The fixture builds
    `postgres_stores(engine, people=True)` and swaps in wrapped `steps` and `runs` stores with
    `dataclasses.replace`. That's where `before_decision`, `decision.made`, `step.claimed` and
    `stop.committed` come from.
  - `AppBundle.tools` and `AppBundle.readbacks` are plain mappings, so the fixture wraps each
    app tool implementation (`before_invoke`, `during_failed_attempt`, `target.invoked`) and each
    read-back adapter (`before_readback`, `readback.observed`) before calling `assemble`.
  - **The people and settings tools aren't in the bundle yet at that point.** `build_engine` adds
    them inside assembly, through `with_settings_tool` and `with_people_tool`
    ([wiring.py:455](../src/gawe/api/wiring.py), [:473](../src/gawe/api/wiring.py), called
    from [:558](../src/gawe/api/wiring.py)), which take `SettingsChanges.tool()` /
    `.readback()` and `PeopleRuns.tool()` / `.readback()`. The fixture wraps those four factory
    methods with pytest's `monkeypatch` on the classes, for the test only, so the callables they
    return carry the same instrumentation as the app's tools. TA-A7, TA-P1 and TA-P2 depend on
    this.
  - `AppBundle.policy_rules` is a path, so TA-S2, TA-S3 and TA-T6 point it at a copy of the
    app's rules file with their one change, written under `tmp_path`.
  - `assemble(..., background=, clock=)` takes the runner and the clock
    ([wiring.py:790](../src/gawe/api/wiring.py)). The clock reaches the executor, approvals,
    audit and settings. The same fixture clock drives `SessionStore`.
- **The cancel handshake needs no fallback.** The test wraps `Orchestrator.cancel` with pytest's
  `monkeypatch` on the class, for that test only. It reaches no private attribute and runs before
  the real method takes the run lock. The design's middleware fallback isn't used.
- **`target.accepted` has two sources**, because the shipped mocks don't record acceptance in one
  place:
  - most mock writes go through `MockOperations.accept`, wrapped the same way and filtered to
    the scenario's operation keys;
  - email doesn't. `MockEmail` calls `MockMailServer.submit()`, which accepts in its own
    transaction and never touches `MockOperations` ([mock_email.py:55](../src/gawe/connectors/mock_email.py)).
    The fixture wraps `submit` on the class: `target.accepted` is written only after the real
    call returns (its transaction has committed), and only once the server's own record for
    that key is confirmed present. A call that raises writes nothing;
  - people changes and settings activations are GAWE's own writes: their acceptance is the
    committed `people_changes` or `tenant_settings_versions` row, read by the oracle, and the
    wrapped tool writes `target.accepted` after the apply or activation returns.
- **Where the tests run.** They're Postgres contract tests, so `make check` skips them without
  `GAWE_TEST_DATABASE_URL`, and `make test-integration` runs them. Each step's verification
  therefore includes `make test-integration`.
- **A schema per scenario, not per module.** The shared `pg_engine` fixture creates one schema
  per test module ([conftest.py:60](../tests/contract/conftest.py)), and
  `recover_interrupted()` scans every unfinished run, across tenants
  ([recovery.py:36](../src/gawe/engine/recovery.py)). So a run left waiting by TA-A1 would be
  recovered by a later restart scenario, and unique tenant ids wouldn't stop it. The fixture adds
  a function-scoped `scenario_db`: a fresh schema with every migration, created for one scenario,
  kept across that scenario's restarts, dropped at its end. It follows `pg_engine`'s pattern and
  sits in `tests/fixtures/temporal/`, leaving `conftest.py` unchanged.
- **Sign-in.** The fixture reuses `TestIssuer` (`tests/oidc_issuer.py`) and the same sign-in
  sequence as `tests/contract/test_oidc_api_postgres.py`'s `Env.sign_in`, written fresh in the
  fixture. The existing test module isn't changed or imported from.
- **Routes used.** `POST /v1/runs`, `/v1/runs/{id}/cancel`, `/v1/runs/{id}/resume`,
  `GET /v1/approvals`, `POST /v1/approvals/{id}/decision`, `POST /v1/people/changes`,
  `POST /v1/settings/proposals`, `GET /v1/runs/{id}`.
- **`it_access`** closes a ticket through `MockTickets.set_status`, the same call
  `test_dispatch_conditions.py` uses.

**To confirm in S1, stopping to report if any fails:**

- scripted `contract_review` plans for the four shapes the catalogue needs: step 1 runs without
  approval and step 2 needs one (TA-R1, TA-C4); both steps run without approval (TA-C3); a single
  `email.send` (TA-R5); a single approved step (the approver scenarios);
- a tenant setting that a later step's decision reads, for TA-S1.

TA-T3 and TA-T4's pre-dispatch failure comes from the tool wrapper raising
`TransientConnectorError` on attempt 1 before calling the real tool, so nothing is sent; the mail
server's own `faults.check()` isn't needed.

## Working rules and verification

Work on a new branch `temporal-authority` from `main` (the approved design, plus this plan
once committed). Don't commit, stage or push; the owner reviews and commits each checkpoint. No
migration. The dev database's Alembic version is recorded before S1 and after S6, and must not
move. Before any command that touches a database, the target is checked to be the test database
the contract suite uses.

Run S1–S6 in order, and stop for the owner's review after each with:

- the diff summary;
- the verification output, with logs in an ignored `bench-results/m38-sN-*.txt`;
- known limits;
- a suggested one-line commit message.

At each checkpoint run:

- `make check` (in the background) and `make check-docs`;
- `make test-integration`, which runs the new tests;
- every benchmark group, with records identical, field by field, to the 2026-12-08 baselines:
  `20261208T043246Z-scripted`, `…043249Z-integrity`, `…043249Z-undo-integrity`,
  `…043251Z-record-changes`, `…043251Z-replay`, `…043253Z-demo`, `…043255Z-effects`.

`make test-schema` runs once, in S6.

**When a scenario disagrees with its prediction** (design D3): it isn't pinned. That scenario is
paused, its causal record, barrier and deadline log and the step, run and audit rows are kept
under `bench-results/m38-evidence/`, and the cause is found first. A harness fault is fixed and
re-run. A difference in GAWE's behaviour is reported in the checkpoint, and the owner accepts or
rejects the new pin before it's written. Other scenarios carry on.

If verification fails twice on the same step, stop and report. A change to approved semantics
needs a new owner decision; routine details may be settled here and recorded.

## S1. The harness (D1)

Under `tests/fixtures/temporal/`:

- **`record.py`: `CausalRecord`.** One list per scenario, appended under a lock with a sequence
  number from one counter. S1 writes `authority.changed`, `process.stopped` and
  `process.started`; S2 adds the rest.
- **`barrier.py`: `Barrier` and `BarrierRegistry`.** The generic part only: a named point that
  blocks the calling thread until released, with a deadline, a "reached" flag, and `abort()`,
  which makes the blocked call raise `Crash`. The registry tracks every barrier in a scenario so
  the runner can abort whichever holds the active job. Boundary-specific wrappers are S2's.
- **`db.py`: `scenario_db`.** The per-scenario schema above.
- **`runner.py`: `TestRunner`.** Implements `Background`. Each job runs on a thread the runner
  starts and owns. Held mode queues jobs until the test releases them. `stop()` stops
  submissions, drops queued jobs (and counts them), aborts the active job through the barrier
  registry with `Crash`, waits for it with a deadline, then joins every thread it started and
  checks each is dead. A thread still alive raises `HarnessFault`.
- **`app.py`: `TemporalApp`.** Builds one process: Postgres stores (`people=True`), the bundle
  (`contract_review` or `it_access`) with its wrapped tools and read-backs, `assemble` with the
  runner and the fixture clock, `create_app` with `OidcAuthenticator`, `DatabaseRoleResolver` and
  `SessionStore`, and a `TestClient`. `restart()` performs the design's five steps and returns a
  new `TemporalApp` on the same database, after `recover_interrupted()`.
- **`people.py`:** seeds a tenant's people and roles (requester, two approvers, an admin and a
  security admin, as the governed pair requires), signs each in through `TestIssuer`, and wraps
  the authority changes. Each returns once its transaction has committed, and says what moved:
  - operator commands `remove_role`, `add_role`, `disable`, `enable`, and governed people
    changes over HTTP: the person's new `auth_revision`;
  - settings changes over HTTP: the tenant's new settings version. A settings change moves no
    person's revision, so it isn't asserted to.
- **`plans.py`:** the scripted plans confirmed above.
- **Tests (`tests/unit/test_temporal_runner.py`, `tests/contract/test_temporal_harness.py`):**
  - `CausalRecord`: sequence numbers are strictly ordered across threads;
  - `Barrier`: it blocks until released; an unreached barrier fails at its deadline instead of
    hanging; `abort()` makes the blocked call raise `Crash`;
  - `TestRunner`: queued jobs are dropped on `stop()`; a job blocked at a barrier is aborted and
    its thread exits; a job that won't exit raises `HarnessFault` at the deadline; no submission
    is accepted after `stop()`;
  - `scenario_db`: two scenarios get different schemas, and a restart in the second recovers
    none of the first's runs;
  - a person signed in over HTTP can start a run and see it;
  - each person change commits and moves `auth_revision`; a settings change commits and moves
    the settings version; a disabled person's next request gets 401;
  - `restart()` leaves no thread of the old process alive, writes `process.stopped` and
    `process.started`, and recovers the scenario's unfinished run.

Suggested commit: `test(temporal): a Postgres HTTP harness with a test-owned runner and restart`

## S2. Barriers, the causal record and the oracle (D2, D4, D5)

Under `tests/fixtures/temporal/`:

- **`record.py`:** the remaining D4 entries: `stop.sent`, `stop.arrived`, `stop.committed`,
  `stop.returned`, `decision.started`, `decision.made`, `step.claimed`, `target.invoked`,
  `target.accepted`, `readback.observed`.
- **`instrument.py`:** the wrappers that write them: the step and run store wrappers; the app
  tool and read-back wrappers; the class-level wraps of the people and settings tool and
  read-back factories; `MockOperations.accept` and `MockMailServer.submit`.
- **`barriers.py`:** built on S1's `Barrier`: `before_decision` (on the transition into READY, holding after it commits),
  held after approval (the runner's held mode), `during_failed_attempt(step, n)`, `before_invoke`
  (writes `target.invoked` after release, immediately before the real call), `inside_target`,
  `before_readback`.
- **`cancel.py`:** the `Orchestrator.cancel` wrapper (`stop.arrived` before the real call) and
  `send_cancel(run_id)`, which sends the request from its own thread and waits for `stop.arrived`
  before returning control to the test.
- **`oracle.py`:** invocation counts per step; target state; the order rule (an effect counts as
  after a change only if its `target.invoked` follows the `authority.changed`); the two cancel
  assertions; the consequence class; and the scenario's disposition (control, accepted snapshot,
  undecided). `Observation` is what the test pins.
- **`catalogue.py`:** the 30 rows as data (id, prediction, disposition, reference link for the
  five references), so S6's results table is generated from it, never written by hand.
- **Tests (`tests/unit/test_temporal_oracle.py`, `tests/contract/test_temporal_barriers.py`):**
  - an effect invoked before a change and read back after it is classified as before;
  - a successful email send writes `target.accepted` backed by the mail server's record; a send
    that raises before or during `submit` writes none;
  - an approved people change and a settings activation each write `target.invoked`,
    `target.accepted` and `readback.observed` through the wrapped factories;
  - a refused attempt with an `executions` row and no `target.invoked` counts as no dispatch;
  - each barrier holds at its boundary in a real run, with the persisted state there as the
    design says (READY with no decision, approved with nothing executed, and so on);
  - `stop.arrived` is written before the run lock is taken: with the lock held by a blocked
    pass, the entry appears while the cancel is still waiting.

Suggested commit: `test(temporal): barriers, a causal record and the authority oracle`

## S3. Requester and approver scenarios (D3)

`tests/contract/test_temporal_authority.py`, first part: TA-R1–R5 and TA-A1–A5, A7, A8. TA-A6
is a reference.

- TA-A1 and TA-A2 decide over HTTP with the approver's own session after the change, and the
  inbox no longer offers the approval:
  - TA-A1: the decision gets HTTP 403 with code `forbidden`, and the audit records
    `approval.refused` with reason `missing_role`;
  - TA-A2: the request gets HTTP 401 at the session check, and nothing is decided or audited as
    a decision.
- TA-R4 and TA-A8 use `restart()`.
- TA-A7 goes through a real settings run over HTTP.
- Each test asserts the persisted state at its barrier, makes the change, releases, and pins the
  `Observation`.

Stop before pinning any scenario whose result differs from its prediction.

Suggested commit: `test(temporal): requester and approver authority scenarios`

## S4. Proposer, settings and rules scenarios (D3)

Second part: TA-P1, P2, TA-S1, S2, S3.

- TA-P1 uses a governed people change and TA-P2 a settings change, both over HTTP, with the
  proposer's `admin` role removed after approval and before apply or activation.
- TA-S1 tightens the setting from S1's confirmation with a settings run while the run waits at
  `before_decision`.
- TA-S2 and TA-S3 restart onto the changed rules file: S2 held after approval, S3 at
  `before_decision`.

Suggested commit: `test(temporal): proposer, settings and rules scenarios`

## S5. Stop, lifetime and live-check scenarios (D3)

Third part: TA-C1, C3, C4; TA-T3, T4, T6; TA-I1, I2. TA-C2, T1, T2 and T5 are references.

- TA-C3 and TA-C4 block step 1 at `before_invoke`, call `send_cancel`, then release. Both cancel
  assertions run, and TA-C1 runs the second one too.
- TA-T3 and TA-T4 make the change inside `during_failed_attempt(step, 1)`.
- TA-T6 adds the test-only approval rule for `clm.get_contract` and approves the step. While the
  read waits at `before_invoke`, the test moves the clock past both the approval's `expires_at`
  and the executor's lease (from the step's last recorded attempt activity), and asserts both
  are passed. It doesn't rely on the default expiry being longer than the lease. Only then does
  it call `restart()`, which stops the old process and runs recovery, and it pins what recovery
  does. If it can't be built without a
  change under `src/`, it becomes the narrower reference the design describes, and the counts
  become 24 new and 6 references. The checkpoint says which.
- TA-I1 and TA-I2 run on `it_access`, held after approval: one closes the ticket, the other
  disables the approver.

Suggested commit: `test(temporal): stop, approval lifetime and live-check scenarios`

## S6. Results, the decision record and verification (D5, D7)

- **`docs/results.md`:** an M38 section generated from `catalogue.py` and the pinned
  observations: one row per scenario (observed, disposition, consequence class, test link),
  references linked to their tests, and counts by consequence class and disposition. No rate.
- **`docs/m38-authority-lifetime.md`:** the decision record, options only, as D7 lays out: the
  input-by-boundary table, the hybrid ceiling option, the six questions, and the scenarios that
  bear on each option. Status "for the owner to decide".
- **`docs/threat-model.md`:** pointers from T73 and T74 to TA-A6. No new rows (D5).
- **`docs/roadmap.md`:** the M38 row, and M39 waiting on the decision record.
- **Verification:** the full checkpoint list, plus `make test-schema` and the dev database's
  Alembic version, unchanged.

Suggested commit: `docs: M38 results and the authority lifetime decision record`

## After S6

Merge to `main` when the owner says. The owner then decides the authority lifetime record before
M39 is designed. The public port waits for the owner.

## Approval and progress record

- Phase 2: design revision 5 approved by the owner on 2026-12-12.
- Phase 3: this plan, drafted 2026-12-12 and reviewed by the owner the same day. Revised for: the
  people and settings tools added inside assembly; email acceptance through
  `MockMailServer.submit`; a schema per scenario; the minimal barrier and causal record moved
  into S1; TA-A1's 403 `forbidden` with audit reason `missing_role`; settings changes asserted
  by settings version; TA-T6's clock moved past expiry and the lease before the restart.
  Approved by the owner on 2026-12-12.
- Phase 4: branch `temporal-authority` from `main` with the approved design; dev DB at Alembic `0018` before S1 and
  after it.
- S1 built 2026-12-12. Confirmed: the four plan shapes reach their expected state
  (`tests/fixtures/temporal/plans.py`: a read then an external email, held for legal; a read
  then a `medium` rating, no approval; one internal email, no approval; one external email,
  held for legal). TA-S1's setting is `review_levels_always`, `["low"]` to `["low", "medium"]`,
  which `low-risk-needs-legal` reads; S1 shows the change commits as settings version 2 and moves
  no person's revision; the decision it changes is measured in its scenario.
- S1 committed. S2 built 2026-12-12. Found while building, none a GAWE finding: an
  approved step stays `awaiting_approval` until the executor takes it, so "held after approval"
  has the approval decided and the step not yet moved; the policy outcome for an approval is
  `needs_approval`; a failed attempt's stored error is the error class's code (`transient`).
  TA-S3's disposition is `control`, as the comparison for TA-S2 (rules read when the decision is
  made); D5 doesn't name it, so the owner may move it.
- S2 committed; the owner kept TA-S3 as `control`. S3 built 2026-12-13: all twelve
  requester and approver scenarios observed what the design predicted, so none paused and
  nothing GAWE does was reported as new. Found while building, none a GAWE finding: a run whose
  only step is denied ends `denied`; an error body is `{"error": {"code", "message"}}`; the
  audit keeps only a payload hash, so TA-A1's `missing_role` is checked against the hash of the
  refusal's payload. TA-R4 disables the requester while the step awaits approval, then approves
  and restarts, in the design's order. Every consequence in S3 is irreversible in D4's sense:
  neither an email nor a settings activation has an M26 undo.
- S3 review (owner, 2026-12-13), fixed before S4, all in the harness:
  - an authority change is recorded only once its transition is there (the role added or
    removed, the status moved) and the person's `auth_revision` went up; a change that changed
    nothing raises `HarnessFault`, so TA-A5 can't pass on a grant that never happened;
  - a failed scenario's evidence is written before its schema is dropped: the causal record,
    each barrier's state, the runner's state and every row in the schema, under
    `bench-results/m38-evidence/` (or `GAWE_M38_EVIDENCE`). The test's outcome comes from a
    report hook added to `tests/contract/conftest.py`, the one change there;
  - `restart()` holds the new runner through recovery, records `process.started`, then
    releases it; TA-R4 and TA-A8 assert that everything the new process did came after;
  - each effect's class and reversibility come from the tool it invoked (its current manifest
    and M26 undo), not from the scenario's row: TA-C3 and TA-C4's `clm.get_contract` is a read,
    and TA-S1's rating is a reversible internal write. A tool whose current versions disagree
    is refused, since the call doesn't carry its version.
- S3 and its review fixes committed. S4 built 2026-12-13: all five proposer, settings
  and rules scenarios observed what the design predicted, so none paused. Each pins a check
  that the change it measures is in force, not just recorded: TA-S1 starts a second run after
  the settings change, which pins version 2 and needs legal for the same rating; TA-S2's
  restarted process asks finance, not legal, for a new run's email, while the old signed
  decision dispatches without being judged again; TA-S3's held decision is aborted by the
  restart and re-judged under the new rules. The rules change is a copy of the app's rules file
  with `external-email-needs-legal`'s approver set to `finance_approver`, read when the next
  process starts.
- S4 committed. S5 built 2026-12-13: all eight stop, lifetime and live-condition
  scenarios observed what the design predicted, so none paused. TA-T6 was built as a new
  scenario with no change under `src/`, so the counts stay 25 new and 5 references. Found
  while building, none a GAWE finding (the first run's pins were wrong, and the kept evidence
  showed why):
  - a cancel that waited on the run lock while both steps ran (TA-C3) returns 200 with the
    run's status, `completed`: the "finds the run finished" branch of the prediction;
  - a read is never read back, so its consequence is `unknown`, not `read back`;
  - `iam.grant_access` declares `side_effect_class: write`, so per-tool classification makes
    TA-I2's grant an internal write, while the catalogue row says external write. S6 counts by
    the per-effect class; the row's `effect` is descriptive only;
  - TA-T6's read is claimed by the old process before it's held, so the recovery order check
    allows that one earlier claim; everything else comes after `process.started`.
  TA-C1 refuses the late approval with 409 `conflict`. `it_access` runs on its own cast (an
  agent, two security admins, two admins) and a ticket file that survives a restart.
- S5 committed. S6 built 2026-12-13. The pins moved from the test file to
  `tests/fixtures/temporal/pins.py`, so the results section is generated without importing a
  test module; `tests/fixtures/temporal/results.py` writes it between markers in
  `docs/results.md`, and `tests/unit/test_temporal_results.py` fails if the two differ. The
  decision record is `docs/m38-authority-lifetime.md`, status "for the owner to decide". T73 and
  T74 point at TA-A6 and the record; no new threat rows. The roadmap has the M38 row and M39 as
  waiting on the record. `make test-schema` needs Docker's CLI on the PATH; it was run with it
  added (330 checks). Dev DB at Alembic `0018` after S6, as before S1.
- Merged into `main` by fast-forward on 2026-12-13. The owner decided the record the same day:
  the original authorization as a ceiling. Revised after the owner's review: a voided approval
  is never used again, people changes keep M33's refusal, a stop starts nothing new; 15 rows
  change in M39, and M38's observations are frozen rather than re-pinned.
