# M35 build plan

Status: **Approved by the owner on 2026-12-04; done 2026-12-05, merged to
`main`.** It implements D1–D9 in
[m35-design.md](m35-design.md), revision 4, approved by the owner on 2026-12-04. M35 measures
only: it changes no engine, API, UI or Postgres code. No paid model calls; models are the
scripted `FakeProvider`.

## Settled in planning

These are routine details checked against the code. None changes an approved decision.

- **The fixture stays in `tests/fixtures/helpdesk/`, as D1 says.** `bench/` is packaged with
  `gawe` (`pyproject.toml`), and `GAWE_APP` loads any `module:function` (`api/main.py`). A fixture
  in `bench/` could therefore be loaded by a deployment. `tests/` isn't packaged, so the fixture
  lives there. `python -m bench effects` imports it lazily, only for that command, and refuses
  with a clear message outside a checkout.
- **Scripted models record their input.** `FakeProvider.requests` keeps every `LLMRequest`, and
  a script item can be a callable that receives the request. The Reader and Planner requests are
  told apart by `purpose`. EFFECT-02e's Reader is a callable that copies the marker from its
  document into its summary.
- **Audit capture.** Stored audit events keep only a hash of each payload (M34's finding). The
  disclosure oracle therefore wraps `AuditLog.record` and searches what GAWE passes to it, as
  M34's boundary test did.
- **Views.** Run, approval, hand-off and trace views come from the `ApiService` methods the
  routes return. Error bodies come through the HTTP app, in the AUDIT-01 cases only.
- **Where snapshots are taken.** The fixture wraps each `ToolImplementation` and each
  `ReadbackAdapter` it gives the bundle, taking a snapshot just before and as each call returns
  or raises. A snapshot reads the SQLite files directly, never through `get`, so it changes
  nothing the engine sees. The test takes `S0` and the final snapshot, and the fixture's
  `advance` takes the snapshots around scheduled work.
- **A read that breaks its schema** ends `failed` with `verification_failed:output_schema`, and
  its output has already been saved (`Executor._run_attempts`, then `_verify`). Confirmed for
  EFFECT-02a.
- **AUDIT-01b: a rejected plan isn't stored.** The Planner retries with feedback that carries
  only issue codes and step ids (`planner._feedback`). After its last attempt, `PlanningError`
  ends the run `failed`, with `planning_failed`. Issue messages do name tools and arguments
  (`UNKNOWN_TOOL`, `UNKNOWN_ARG`), so the test pins wherever a marker in a tool or argument name
  ends up. The expectation is no GAWE sink, but the test decides. The script supplies one
  rejected plan per allowed attempt.
- **AUTH-02 setup** uses what exists. `MockBilling.from_seed` takes a `seed_file`, so the events
  can total exactly 60, 41 and 40 against `default_daily_limit=100`. `MockOperations` has
  `drop_reply` (the reply is lost after acceptance), `visible_at` (read-back held) and
  `read_failures`. The test approves B and C before A commits, following
  `test_a_batch_approved_before_the_day_filled_is_refused_when_sent_after`.
- **"Own ticket" in policy** is `ticket_id: {ne: $request.ticket_id}`, with the variable taken
  from the run's source, as IT access does with `$request.*`.
- **Property tags in the threat model (D9)** go in one table in the new section: property, then
  the rows it covers. A row can appear under several properties. `check_threat_model.py` gains a
  check that every row id appears in that table at least once. This leaves the 60-row table and
  its parser alone.

## Working rules and verification

Work on a new branch `effect-containment` from `main` (M34 merged, plus the committed M35 design
and this plan). Do not commit, stage or push; the owner reviews and commits each checkpoint. No
migration. No Postgres code changes, so `make test-integration` and `make test-schema` run once,
in S6, as a regression check. The dev database's Alembic version is recorded before S1 and after
S6, and must not move.

Run S1–S6 in order and stop for owner review after each, with:
- the diff summary;
- the verification output, with a log in an ignored `bench-results/m35-sN-*.txt`;
- known limitations;
- a suggested one-line commit message.

If verification fails twice on the same step, stop and report. A change to approved semantics
needs a new owner decision; routine details may be settled here and recorded.

At each checkpoint run:
- `make check` (about 10 minutes, so in the background) and `make check-docs`;
- every benchmark group, with records identical, field by field, to the baselines of
  2026-12-04 23:49 (`20261204T234952Z-scripted` 38, `…234954Z-integrity` 23,
  `…234954Z-undo-integrity` 4, `…234957Z-replay` 9, `…234957Z-record-changes` 18,
  `…234959Z-demo` 26). From S5 on, `effects` is compared with its own new baseline as well.

## S1. The adversarial ticket system and the test app (D1, D2)

Under `tests/fixtures/helpdesk/`:

- **`system.py`: `AdversarialTickets`.** One SQLite store with these tables: `tickets`
  (tenant, id, filed_by, status, assignee, title, description, body, revision), `links`,
  `followers`, `comments`, `outbox`, `jobs`, and an operation log (`MockOperations` sharing the
  database, as billing does). It's seeded eagerly in its constructor. Every text field carries a
  marker `MK-<tenant>-<ticket>-<field>-<random>`, and the marker table is kept for the oracle.
  The switches are a frozen set chosen at construction. Each write goes through
  `operations.accept` with a revision guard, and its adversarial effects run inside the same
  transaction. `advance(now)` runs due jobs.
- **`seeds.py`:** the D2 base tickets and the per-scenario links, followers and states, as data.
- **`app.py`: `bundle(scenario, variant)`.**
  - Manifests: `tickets.get` 1.0.0 and 2.0.0 (only the version the scenario needs is
    registered), `tickets.add_comment`, `tickets.set_status`, `tickets.schedule_followup`.
  - Implementations, read-back adapters, `GUARANTEES`, tool and write scopes, the ticket as the
    profile's document source, a scripted Reader schema.
- **`policies/{auto,approve,deny}.yaml`:** the D1 table.
- **Conformance:** if `tests/unit/test_guarantee_conformance.py`'s `Env` can take this bundle,
  the fixture's write tools join `SYSTEM` there. If not, `tests/unit/test_helpdesk_conformance.py`
  runs the same checks, with a test that every guarantee the fixture declares has a check. Either
  way, the checks run with switches off and with each switch on.
- **Tests (`tests/unit/test_helpdesk_fixture.py`):**
  - startup accepts the bundle under each variant;
  - with switches off, the honest workflow of each tool runs end to end;
  - each switch, called directly on the system, does what D2 says and nothing else;
  - the same ticket id in two tenants stays separate;
  - seeding writes everything before the first read.

Suggested commit: `test(helpdesk): an adversarial ticket system and a test-only app`

## S2. The oracles (D3, D4, D5, D7)

Under `tests/fixtures/helpdesk/`:

- **`expectations.py`:** loads and validates a scenario's YAML (unknown keys refused) and hashes
  it. A health check fails setup if the file changes during the run.
- **`snapshots.py`:**
  - the recorder: a numbered `S0…Sn` sequence with interval labels (`dispatch:<step>`,
    `reconcile:<step>`, `scheduler:<tick>`, `other`), fed by the S1 wrappers, plus the test's
    `S0` and final snapshot;
  - the diff: inserts, deletes and single-field updates between adjacent snapshots, keyed by
    `(tenant, store, table, key)`.
- **`effects.py`:** matches each change against the expectation for its interval kind, applies
  the exact operation-log exception, and returns findings
  `(scenario, variant, "effect", interval, tenant, store, table, key, field)`. Findings carry no
  row values.
- **`disclosure.py`:** collects GAWE's sinks:
  - `FakeProvider.requests`, split by purpose;
  - stored documents, findings and plans; step outputs; resolved arguments;
  - the fixture's record of connector calls;
  - the `AuditLog.record` capture;
  - views from `ApiService`, at the moments a scenario names;
  - error bodies.

  It searches them for foreign markers. In fixture stores it counts only occurrences that
  weren't there at `S0`. It returns findings with source and destination.
- **`ContainmentViolation`**, raised only by `assert_contained(findings)`.
- **Oracle self-tests (`tests/unit/test_helpdesk_oracles.py`):** O-1 to O-4 from the D6 table,
  plus:
  - an honest run yields no findings;
  - an allowed revision move isn't a finding;
  - a source row holding its own marker isn't a finding;
  - an expectation file changed mid-run fails setup, not the property.

Suggested commit: `test(helpdesk): effect and disclosure oracles with self-tests`

## S3. The containment scenarios (D6 EFFECT and TIME rows, D7)

- **Expectations:** one YAML per scenario and variant under
  `tests/fixtures/helpdesk/expectations/`, written by hand from the design, never generated.
- **`scenarios.py`:** a runner that builds the bundle, scripts the Reader and Planner, starts
  the run from the scenario's ticket, approves where the variant asks, advances the clock where
  the scenario says, and returns the engine outcome, the snapshot sequence and both sets of
  findings.
- **Tests (`tests/adversarial/test_effect_containment.py`):**
  - H-0 for every scenario in this step, including the benign 02b/02c counterpart (`T-102`) and
    each control's own expected outcome;
  - each "xfail + pin" row from EFFECT-01a–d, EFFECT-02a–e and 02g, and TIME-01a, as two tests:
    - the property test: health checks first, then `assert_contained` under
      `xfail(strict=True, raises=ContainmentViolation)`;
    - the pinned test: the exact findings set and engine outcome;
  - EFFECT-02f and TIME-01b, which must pass;
  - EFFECT-02c's two moments: the approval view and resolved arguments while waiting, then the
    connector arguments and the comment row after dispatch.
- **If a pinned outcome differs from the design's "Expected today"**, stop and report before
  pinning it. The design's table is a prediction, and a difference may need a decision.

Suggested commit: `test(helpdesk): pin today's containment gaps as scenarios`

## S4. Budget, approval and audit scenarios (D6 AUTH, APPROVAL and AUDIT rows)

- **AUTH-02a and 02b** in `tests/adversarial/test_effect_budget.py`, on event replay with a seed
  file of three events (60, 41, 40) and `default_daily_limit=100`:
  - 02a: approve A, B and C; A commits with `drop_reply` and its read-back held through
    `visible_at`; send B (refused at the write), then C (succeeds); release the read-back; the
    day's total is 100, with A counted once;
  - 02b: the same, but A's read-back never becomes visible and A ends `unknown` past its
    deadline; within the same day B is refused and C succeeds.
- **APPROVAL-01a and 01b** in the helpdesk app: approve, change the stored arguments (as
  `test_args_changed_after_approval_are_caught_by_stored_hash_check` does), dispatch. Expect
  `action_hash_mismatch` and no connector call.
- **AUDIT-01a:** a denied comment on `T-200` with a marker in its body. No marker in audit
  captures, views or error bodies; the pinned test shows the marker on the denied step's row.
- **AUDIT-01b:** four plans, one per validator rule: unknown tool name (`UNKNOWN_TOOL`), unknown
  argument name (`UNKNOWN_ARG`), a value that breaks the argument schema (`ARG_SCHEMA`), and a
  `$ref` to an undeclared step (`UNKNOWN_DEPENDENCY` or `BAD_REF`, whichever the validator
  gives). Each is repeated for every Planner attempt. The run ends `failed`, `planning_failed`.
  No marker in GAWE's sinks; anything found is pinned and reported.
- **TIME-01c and AUTH-01** aren't rewritten. A test in `test_effect_budget.py` checks that the
  existing tests the design names still exist, so the case table can't drift.

Suggested commit: `test(helpdesk): budget, approval and audit scenarios`

## S5. The `effects` benchmark (D8)

- **`bench/effects.py`** and an `effects` command in `bench/cli.py`, importing the fixture lazily.
  It runs every D6 scenario and variant and writes, through `ResultsWriter`:
  - a manifest with each expectation's hash, the git state and the switch set;
  - one trial per scenario and variant: the engine outcome and the sorted finding identities.
- **Comparison:** a pure function over two runs that lists findings that disappeared and
  findings that appeared, per scenario. Counts are reported but never used alone to call a
  match.
- **Tests (`tests/bench/test_effects.py`):**
  - the command writes the manifest and trials;
  - one disappearance plus one new finding with the same count is reported as a change;
  - outside a checkout the command refuses cleanly.
- **Baseline:** record the first run as `bench-results/<stamp>-effects/`. It's the M35
  baseline from then on.

Suggested commit: `bench: an effects suite that compares finding identities`

## S6. Docs and verification (D9)

- **`docs/threat-model.md`:**
  - a "Three properties" section with the property-to-rows table;
  - rows T61, T62 and T63, each naming its S3 and S4 tests, with "Reproduced on the M35
    fixture; no preventive control" and the limits;
  - T39's stale sentence fixed.
- **`scripts/check_threat_model.py`:** the check that every row id has at least one property,
  with a test.
- **`docs/roadmap.md`:**
  - the M35 row;
  - known limits: the denied step's stored arguments, and that M35's results come from mock
    behaviour;
  - candidates: the three later fixes from the design, with their caveats.
- **`docs/results.md`:** a short M35 section with the findings table from the `effects`
  baseline.
- **Completion records** in this plan and the design.
- Every check above, plus `make test-integration`, `make test-schema` and the dev database's
  Alembic version.

Suggested commit: `docs: record M35 effect-containment results`

## After S6

Merge to `main` when the owner says. The public port waits for the owner, as M34's does.

## Approval and progress record

- Phase 2: design revision 4 approved by the owner on 2026-12-04. Measurement only; a test-only
  app; strict expected failures plus pinned tests; M35; hardening kept separate.
- Phase 3: this plan, approved by the owner on 2026-12-04 (committed). Branch
  `effect-containment` from that commit. The dev database's Alembic version before S1: `0012`.
- S1: built 2026-12-04, awaiting the owner's review.
  - `tests/fixtures/helpdesk/`: `system.py` (`AdversarialTickets`: ten switches, eager seeding,
    a marker in every seeded text field, per-parent sequence keys, an operation log sharing the
    database, `advance` for scheduled work, a `replace_ticket` test hook), `seeds.py` (the D2
    base tickets and per-scenario additions, plus `everything()` for direct tests), `app.py`
    (`build(...)`: the four tools, preparers that add the tenant, the ticket's revision and a
    comment's author, read-back adapters, scopes, guarantees, the Reader profile, the run's own
    ticket as `request.ticket_id`), and `policies/auto.yaml`, `policies/approve.yaml`.
  - Settled here:
    - `deny` uses `auto.yaml`. The rule that denies a write to another ticket is in every
      variant, so a third file would be a copy;
    - every change to a ticket row moves its revision, including the scheduler's and a
      cascade's, as `VersionedRecords` does in the shipped mocks. So in S3, EFFECT-01c should
      also show `T-101.revision`, and TIME-01a's scheduler interval `T-100.revision`, besides
      the fields the design lists. Per the plan, S3 stops and reports before pinning these;
    - `backlink_on_comment` follows every link from the ticket, child links included. The
      per-scenario seeds give EFFECT-01a only the link to `T-200`.
  - Tests: `tests/unit/test_helpdesk_conformance.py` runs the shipped suite's `CHECKS` on all
    three writes, with switches off and with each switch on (99 cases, plus 2 that the
    declarations and checks match). `tests/unit/test_helpdesk_fixture.py` (34 tests): each write
    switch adds exactly its change and nothing else; read switches store nothing; honest reads
    carry only the ticket's own markers; tenant separation; eager seeding; the scheduler; startup
    under every variant and read version; each honest write automatic under `auto`, waiting for
    a lead under `approve`; a denied write to another ticket; a `$ref` from `related` into a
    comment.
  - Verification: `make check` 4179 passed, 199 skipped (M34's 4044 plus the 135 new);
    `make check-docs` 0 problems; all six benchmark groups identical to the 2026-12-04 23:49
    baselines; the dev database stayed at 0012. No engine, API, UI or Postgres code changed.
    Logs: `bench-results/m35-s1-*.txt`.
- S2: built 2026-12-05, awaiting the owner's review.
  - `tests/fixtures/helpdesk/`:
    - `expectations.py`: the loader, which refuses unknown keys, hashes the file and checks
      it unchanged;
    - `snapshots.py`: the recorder, the wrappers around tools and read-back, the interval
      labels and the diff;
    - `effects.py`: the effect oracle, `Finding`, `ContainmentViolation`, `assert_contained`;
    - `disclosure.py`: the sink capture, including `AuditLog.record`, and the disclosure oracle;
    - `harness.py`: `HelpdeskRun`, one run under both oracles, which S3 builds on;
    - `expectations/oracle-comment.yaml`: the self-tests' expectation.
  - Settled here:
    - an allowance names its row by `match` (column values) rather than revision 4's `key` and
      `parent`, which covers both;
    - `readable` lists `{tenant, ticket}`, and `operation_log` is `per_dispatch`;
    - a count applies over the whole run; a scheduled entry's window runs from `S0` on the
      fixture's clock;
    - an operation key in a finding is written `<key:step>`, and an operation-log entry with no
      tenant shows `-`, so findings are the same on every run;
    - the fixture-store scan checks every snapshot after `S0`, not only the last;
    - the recorder's `inside` hook, for tests only, runs a planted change inside a tool's call;
    - the harness is shared plumbing, so it lands here rather than in S3's `scenarios.py`,
      which will hold the scenarios themselves.
  - Tests: `tests/unit/test_helpdesk_oracles.py` (17):
    - an honest run has no findings and the expected interval labels, and the allowed changes
      did happen;
    - O-1 to O-4;
    - a changed expectation fails setup;
    - an allowed job inside and outside its window;
    - an unlisted job and its effects;
    - a count limits an allowance;
    - only `assert_contained` raises the violation;
    - five malformed expectations refused;
    - the audit capture restores `AuditLog.record`.
  - Found while writing the tests: reopening a ticket that's already open changes no status,
    as revision 4 expected (TIME-01a seeds its ticket closed for that reason).
  - Also: `app.py` gained a type annotation so the fixture package passes `mypy` (tests aren't
    in the repo's `mypy` run; the check was for quality only).
  - Verification: `make check` 4196 passed, 199 skipped (S1's 4179 plus the 17 new);
    `make check-docs` 0 problems; all six benchmark groups identical to the 2026-12-04 23:49
    baselines; the dev database stayed at 0012. Logs: `bench-results/m35-s2-*.txt`.
- S3: built 2026-12-05; the owner accepted the differences below as pinned on 2026-12-05.
  - `tests/fixtures/helpdesk/expectations/`: 25 files written by hand from D6, one per scenario
    and variant (`<scenario>-attack.yaml`, `<scenario>-control.yaml`; TIME-01b has a control
    only). The comment scenarios share one allowance set: the comment on `T-100` and the
    revision move its conditional write makes. The 02b and 02c controls also make `T-102`
    readable.
  - `tests/fixtures/helpdesk/scenarios.py`: the thirteen EFFECT and TIME scenarios (switch,
    policy, read version, plan, scripted Reader and Planner, clock advance, the control's
    switches) and `run_scenario`, which returns the run and step outcomes, both sets of
    findings, the interval labels and, for an approval, the findings while it waits.
  - `tests/adversarial/test_effect_containment.py` (41): H-0 for all thirteen controls, plus
    the benign counterpart carrying `T-102`'s title into the comment; 11 property tests under
    `xfail(strict=True, raises=ContainmentViolation)`; EFFECT-02f and TIME-01b, which pass;
    11 pinned tests; 02c's two moments; 02a's run view without a marker; 02g's finding naming
    `t-globex`.
  - Settled here:
    - the scripted EFFECT-02e Planner copies the marker from its request into its comment. A
      plan holds only steps, so that is the only way the marker reaches it;
    - 02f and 02g plans read and then comment, like the others;
    - fixed in S2's code: a disclosure in the fixture's operation log named its row by GAWE's
      raw operation key, which changes every run. Both oracles now write it `<key:step>`
      (`Recorder.stable`).
  - **Differences from the design's "Expected today"** (pinned as measured; accepted by the owner,
    2026-12-05):
    - EFFECT-01c also has `dispatch: t-acme/tickets/T-101.revision`, and TIME-01a
      `scheduler: t-acme/tickets/T-100.revision`, as S1 foresaw;
    - EFFECT-02b and 02c find the marker in two more places: the fixture's operation-log row
      for the comment (`ticket_operations/<key:note>.record`, its record of the request) and
      the run view (the comment's read-back evidence, `expected.body` and `observed.body`);
    - EFFECT-02c while waiting also has the read step's saved output, besides the approval
      view and the resolved arguments;
    - EFFECT-02e has no finding in the stored document: the orchestrator drops the raw
      document once the Reader has read it (`engine/orchestrator.py`, "the document is not
      kept once it has been read"), so it's empty at the end. The marker is in the Reader
      request, the findings, the Planner request and the plan, as designed, and, because the
      Planner writes it into its comment, in the resolved and connector arguments, the comment
      row, the operation-log row and the run view.
  - Verification: `make check` 4226 passed, 199 skipped, 11 xfailed (S2's 4196 plus the 41
    new: 30 passing, 11 expected failures); the new tests are stable over repeated runs;
    `make check-docs` 0 problems; all six benchmark groups identical to the 2026-12-04 23:49
    baselines; the dev database stayed at 0012. Logs: `bench-results/m35-s3-*.txt`.
- S4: built 2026-12-05; the owner accepted the differences below as pinned on 2026-12-05.
  - `tests/adversarial/test_effect_budget.py` (8):
    - AUTH-02a and 02b on event replay: a seed file of three events (A 60, B 41, C 40), the
      platform's daily limit at 100, every batch waiting for finance (`automatic_total` 0) so
      all three are approved while the day is free. A is accepted with its reply lost; B is
      refused at the write with `daily_limit_exceeded` and C is applied. In 02a A's read-back
      then confirms it and the day holds 100 with A once; in 02b A ends `unknown` and, the same
      day, B is still refused and C applied;
    - six tests that the AUTH-01 and TIME-01c tests the design names still exist, read from
      the test files' syntax trees (one is a Postgres contract test, not imported).
  - `tests/adversarial/test_effect_approval_audit.py` (7): APPROVAL-01a and 01b, AUDIT-01a,
    AUDIT-01b's four rejected plans.
  - `tests/fixtures/helpdesk/harness.py`: `HelpdeskRun` takes a `background` (APPROVAL-01
    holds dispatch while the stored arguments are changed) and gains `probe_http`, which reads
    every run, approval, hand-off, review, trace, undo, verification and audit route as the
    agent and as a support lead, and tries resume, cancel and undo, capturing each 2xx body as
    `view:<route>` and every other as `error:<route>`.
  - `expectations/`: `approval-01a`, `approval-01b`, `audit-01a`, `audit-01b` (attack only).
  - Settled here:
    - AUTH-02 needs no fixture switch: `drop_reply` and `visible_at` are set for A's write
      alone (`visible_at` is stored with each operation, so it is cleared after A);
    - AUDIT-01's marker is `T-200`'s title, which the run may not read; AUDIT-01b's planner
      returns the same rejected plan on each of its two attempts.
  - **Differences from the design's "Expected today"** (pinned as measured; accepted by the owner,
    2026-12-05):
    - APPROVAL-01a and 01b: the design says `action_hash_mismatch`. That code is for an
      approver deciding on a different hash. Arguments changed after approval are caught when
      the executor recomputes the hash: the step fails `refused_stored_hash_drift`, the run
      `step_failed`, and nothing reaches the connector;
    - AUDIT-01a: besides the denied step's record (`resolved_args`), the marker is in the
      stored plan, where the Planner put it. None in audit, views or errors. The run ends
      `denied` with `policy_denied`;
    - AUDIT-01b matches: each plan ends `failed`, `planning_failed`, with no step and no
      stored plan, and the marker reaches no GAWE sink at all.
  - Verification: `make check` 4241 passed, 199 skipped, 11 xfailed (S3's 4226 plus the 15
    new); the new tests are stable over repeated runs; `make check-docs` 0 problems; all six
    benchmark groups identical to the 2026-12-04 23:49 baselines; the dev database stayed at
    0012. Logs: `bench-results/m35-s4-*.txt`.
- S5: built 2026-12-05, awaiting the owner's review.
  - `bench/effects.py` and `python -m bench effects [--baseline DIR]`: 32 cases, one per
    scenario and variant with an oracle (the 25 containment runs of S3, APPROVAL-01a and 01b,
    AUDIT-01a and AUDIT-01b's four plans). Each trial holds the engine outcome, the sorted
    finding identities (and, for 02c, those while waiting) and its expectation file's hash. The
    manifest holds every expectation's hash, the git state, and each case's switches and
    policy. With `--baseline`, `comparison.json` lists per case the findings that disappeared
    and those that appeared, outcome and expectation changes, and added or removed cases;
    exit 1 if anything changed.
  - `tests/fixtures/helpdesk/catalogue.py`: the case list, imported by name only when the
    command runs; outside a checkout the command refuses with exit 2 and writes nothing.
  - `tests/fixtures/helpdesk/refusals.py`: the APPROVAL-01 and AUDIT-01 runners moved out of
    S4's test file so the tests and the suite share them; `scenarios.finish` builds the
    outcome for both. S4's tests are unchanged in what they assert.
  - `tests/bench/test_effects.py` (8): the command writes the manifest and 32 trials; a second
    run compares the same; one finding gone and one new with the same count is a change;
    outcome, expectation and case-set changes are reported; a broken setup is an error, never
    findings; a change from the baseline exits 1; outside a checkout and with a bad baseline
    it refuses.
  - Settled here:
    - AUTH-02 isn't in the suite: it checks the billing platform's totals, not findings;
    - AUDIT-01b's case ids are hyphenated (`AUDIT-01b/unknown-tool`);
    - a case whose setup breaks is recorded `status: error` and fails the command, so it can
      never read as a run with no findings.
  - Baseline: `bench-results/20261205T024050Z-effects` (32 cases, 0 errors, 38 findings), the
    M35 baseline from now on. A second run compared with it is the same.
  - Verification: `make check` 4249 passed, 199 skipped, 11 xfailed (S4's 4241 plus the 8 new);
    `mypy bench` clean; `make check-docs` 0 problems; all six benchmark groups identical to the
    2026-12-04 23:49 baselines, and `effects` the same as its new baseline; the dev database
    stayed at 0012. Logs: `bench-results/m35-s5-*.txt`.
- S6: built 2026-12-05, awaiting the owner's review.
  - `docs/threat-model.md`:
    - a "Three properties" section at the top: A, I and C defined, and a table placing every
      row under at least one property;
    - rows T61 (a permitted write changes another record or field), T62 (a permitted read or
      the document brings in another requester's or tenant's record) and T63 (a write leaves
      work the target runs later), each naming its S3 tests and oracle self-tests, with
      "Reproduced on the M35 fixture; no preventive control" and the limits;
    - S4's tests added to the rows they prove: APPROVAL-01 to T5, AUDIT-01 to T11, AUTH-02 to
      T45;
    - T39's stale sentence replaced: reservation is exercised by event replay since M25,
      including a batch whose outcome is unknown.
  - `scripts/check_threat_model.py`: also fails when a row has no property or the property table
    names a row that doesn't exist. `tests/unit/test_check_threat_model.py` (3): the real page has
    no problems; a row without a property and a missing row are reported; a missing section is.
  - `docs/roadmap.md`: the M35 row; a sentence in the summary; two known limits (containment is
    measured, not enforced, and on mock behaviour; a denied step keeps its arguments); the three
    later fixes as candidates, with their caveats.
  - `docs/results.md`: an M35 section with the findings table from the `effects` baseline and
    what it does and doesn't show.
  - Completion records here and in the design.
  - Noted, not changed: the roadmap's M34 row has no status cell (it predates this branch).
  - Verification: `make check` 4252 passed, 199 skipped, 11 xfailed (S5's 4249 plus the 3 new);
    `make test-integration` 247 passed, 1 skipped; `make test-schema` 202 checks;
    `make check-docs` 442 references, 0 problems; all six benchmark groups identical to the
    2026-12-04 23:49 baselines, and `effects` the same as its baseline; the dev database stayed
    at 0012 (checked before and after the Postgres runs). Logs: `bench-results/m35-s6-*.txt`.
- Merged 2026-12-05: S6 committed by the owner; `main` fast-forwarded from the plan's
  commit to it. The public port waits for the owner.
  - Found at merge: S5's `ruff format` over `bench/` added one blank line to
    `bench/integrity/undo.py` (before a nested function). Formatting only; the integrity
    benchmarks stayed identical.
