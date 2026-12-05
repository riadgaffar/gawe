# M34 build plan

Status: **Approved by the owner on 2026-12-04; done 2026-12-04, S1–S4 verified.** It implements D1–D11 in
[m34-design.md](m34-design.md), revision 3, approved by the owner on 2026-12-04. No paid model
calls; runs are driven by the scripted model or test doubles.

## Before S1

- The owner confirms that every existing GAWE database holds only development, demo or test data
  (design D10). Known today: the private dev database, the demo database, public's dev database
  and throwaway test schemas.
- A finding from planning that settles D7's open point: **the engine never re-plans.** Every run
  gets `plan_version=1` (`Orchestrator._plan`), and memory-store steps carry no plan version.
  So no path today can show an older plan's approval in either store; the Postgres current-plan
  join is defensive. S1 tests that join directly with a second plan written in SQL. The memory
  store needs nothing now; if re-planning is ever added, it must gain plan versions first, and a
  note in `docs/roadmap.md` (known limits) says so.

## Working rules and verification

Work on a new branch `decision-reasons` from `main` (after the M32 follow-ups, plus the committed M34
design and this plan). Do not commit, stage or push; the owner reviews and commits each checkpoint. No
migration.

**Databases.** Postgres tests run only in throwaway `gawe_store_*` schemas or a throwaway
database:
- scripts that call `psql` run under bash with `set -euo pipefail` and print their target first;
- the dev database's Alembic version is recorded before and after each step, and must not move.

Run S1–S4 in order and stop for owner review after each, with:
- the diff summary;
- the verification output, with a log in an ignored `bench-results/m34-sN-*.txt`;
- known limitations;
- a suggested one-line commit message.

If verification fails twice on the same step, stop and report. A change to approved semantics
needs a new owner decision; routine details may be settled here and recorded.

At each checkpoint run:
- `make check` and `make check-docs`;
- every benchmark group with records identical to the baselines of 2026-12-03 22:09
  (`20261203T220858Z-scripted` 38, `…220900Z-integrity` 23, `…220900Z-undo-integrity` 4,
  `…220902Z-replay` 9, `…220903Z-record-changes` 18, `…220904Z-demo` 26), compared field by
  field. A step that moves one reports it first;
- `make test-schema` and `make test-integration` when Postgres code changes (S1, S2);
- `make ui-check` when the UI changes (S3).

## S1. The store and the integrity check (D5, D7)

- **`ApprovalStore.for_run(run_id)`** in the protocol, the memory store and Postgres. Postgres
  uses the same columns and current-plan join as `_FOR_STEP`, without the step filter, ordered by
  step and `requested_at`.
- **Contract tests**, both stores (`tests/contract/`):
  - grouped by step, `for_run` equals `for_step` for every step of a run with several steps and
    several requests per step;
  - an unknown run returns `[]`;
  - Postgres: a run given a second plan in SQL (`current_plan_version = 2`, with a reused step
    key) returns only the new plan's approvals from both methods.
- **Trace check for system closures** (`src/gawe/api/trace.py`): a decision by `gawe.system`
  must match an `approval.closed` event whose payload is `{approval_id, step_id, reason}` with
  `reason` equal to the stored comment. Tests: a closure passes; a changed stored reason fails;
  a person's decision still passes, and a changed comment still fails.

Suggested commit: `feat(approvals): read a run's approvals at once; trace checks system closures`

## S2. The API (D1, D2, D3, D4, D6, D7a, D8)

- **Choosing the decision:** a pure function `step_decision(records, action_hash)` beside
  `state_for`, using its rule: the latest request for that hash, if decided. A system decision
  gives `comment: null` and `closed_because: <stored comment>`; a person's gives
  `closed_because: null`.
- **Views:** `StepView.decision` (`DecisionView`: outcome, decided_by, decided_at, comment,
  closed_because) built from one `for_run` call per run view; `ApprovalView.comment`.
- **Tests** (`tests/api/`, `tests/unit/`):
  - shown: rejected with a reason, to alice and to another person in the tenant; approved
    without one, `comment: null`;
  - access: a script reads the reason on its own run; a same-tenant script gets `404` for
    another's run and doesn't see it in the list; another tenant gets `404`;
  - which request: an older decided request then a newer pending one for the same hash gives
    `decision: null`; a superseded snapshot's closure isn't shown;
  - closures: each `run_*` code a run can end with (completed, failed, cancelled, denied,
    unknown) comes back in `closed_because`, never in `comment`;
  - `ApprovalView.comment` after a decision;
  - **live update, API half:** open the run's event stream, decide as bob, and receive the
    `approval.decided` event; cancel a run with an open approval and receive `approval.closed`;
    then the run view shows the decision or closure;
  - **model and policy boundary (D4)**, in `tests/unit/test_decision_reasons.py` with the
    contract-review app and recording wrappers around the Reader, the Planner and the policy
    engine:
    - run A on contract `C-T1`: the rating step needs legal approval; bob approves with the
      reason `REASON-7f3e…` (a fixed unique string); the email step after it is evaluated;
    - run B, same tenant, same contract: its rating step reads run A's rating as history;
    - first assert the fixture: at least one policy evaluation in A after the decision, at least
      one Reader and one Planner call in B, and B's history read includes run A's step;
    - then assert the reason is in none of those recorded inputs, nor in any event payload of A
      or B.

Suggested commit: `feat(api): show each step's decision and reason on the run`

## S3. The UI (D3, D6, D7a, D8, D9)

- **Types:** `DecisionView` in `ui/lib/api-types.ts`; `StepView.decision`; `ApprovalView.comment`.
- **Text:** a pure helper in `ui/lib/decision-view.ts`: "Approved by `<id>`", "Rejected by
  `<id>`" with the time, the reason labelled as that person's words, and the closure table from
  D3 with its fallback. Never "Rejected by" for `gawe.system`.
- **Run page** (`ui/app/runs/[id]/page.tsx`): the decision under the step's status; the reason in
  a `white-space: pre-wrap` block, as text.
- **Approval card:** the field becomes "Reason (optional). Visible to everyone who can access this
  run, including authorized API clients."
- **Tests:**
  - node tests for the helper: each outcome, each closure code and the fallback, no "Rejected by"
    for the system;
  - render tests: rejected-with-reason, approved-without-reason, closed-by-system; a reason with
    `<b>` markup renders as literal text; the card's label;
  - **live update, page half:** a `LiveRefresh` render test that a plain `audit` event triggers a
    refresh.

Suggested commit: `feat(ui): show who decided a step, when and why`

## S4. Docs and verification (D10, D11)

- **Docs:**
  - `docs/api.md`: `decision` on steps, `comment` on approvals, who can read them, the closure
    codes, and D5's limits (the run page doesn't re-check the text; the trace does);
  - `docs/demo-script.md`: the approvals bullet says the requester sees the reason;
  - the threat model: a new row, "an approver's reason leaks or misleads", naming the S1–S3 tests
    for access, closures, the model and policy boundary and tampering;
  - `docs/roadmap.md`: the M34 row; the known-limits note on re-planning and the memory store;
  - both completion records.
- **Manual check** in a browser: alice's run page open while bob rejects with a reason, then
  while a run with an open approval is cancelled; both show without a reload. The owner runs it,
  or I do in the built-in browser if the owner starts the stack for it.
- Every check above.

Suggested commit: `docs: record verified M34 results`

## After S4

Merge to `main`, then the public port: the code, tests and public docs. `docs/m34-design.md` and
this plan go public as other milestones' do; their commit ids become plain wording.

## Approval and progress record

- Phase 2: design D1–D11 approved by the owner on 2026-12-04 (revision 3), with visibility A,
  optional reasons, and M34 separate from M33.
- Phase 3: this plan, approved by the owner on 2026-12-04.
- D10: the owner confirmed on 2026-12-04 that every existing GAWE database holds only
  development, demo or test data.
- S1: built 2026-12-04, reviewed and committed by the owner.
  - `ApprovalStore.for_run` in the protocol, the memory store and Postgres (same current-plan
    join as `for_step`; a malformed run id returns `[]`).
  - The trace checks a `gawe.system` closure against its `approval.closed` event.
  - Tests: three store contract tests (the older-plan one is Postgres only) and two trace tests.
    The system-closure trace test fails on the old trace code.
  - The contract tests' `Backend` gained `conn` (Postgres only) for writing rows the stores don't.
  - Verification: `make check` 4027 passed, 199 skipped; `make check-docs` 0 problems;
    `make test-integration` 247 passed, 1 skipped; `make test-schema` 202 checks; all six
    benchmark groups identical to the baselines; the dev database stayed at 0012. Logs:
    `bench-results/m34-s1-*.txt`.
- S2: built 2026-12-04, reviewed and committed by the owner.
  - `latest_request` and `step_decision` in `gawe.core.approvals`; `state_for` now uses
    `latest_request`, so the run page and execution apply one rule.
  - `DecisionView` on `StepView.decision`, built from one `for_run` per run view;
    `ApprovalView.comment`, null for a system closure.
  - Settled here: the run's event stream carries audit events with hashes only, so a reason
    can't reach it; the boundary test captures what GAWE passes to `AuditLog.record` instead,
    since stored events keep only payload hashes.
  - Tests: `tests/api/test_decision_reasons.py` (shown, script access in detail and list,
    closures, the open stream for a decision and a cancel); `tests/unit/test_step_decision.py`
    (which request counts, every `run_*` code); `tests/unit/test_decision_reasons_boundary.py`
    (D4). A reason planted in the `approval.decided` payload fails the D4 test.
  - Verification: `make check` 4044 passed, 199 skipped; `make check-docs` 0 problems;
    `make test-integration` 247 passed, 1 skipped; `make test-schema` 202 checks; all six
    benchmark groups identical; the dev database stayed at 0012. Logs: `bench-results/m34-s2-*.txt`.
- S3: built 2026-12-04, reviewed and committed by the owner.
  - `ui/lib/decision-view.ts` (the text, the closure table and its fallback) and
    `ui/components/StepDecision.tsx`, shown under each step's status on the run page.
  - Settled here: the decision is its own component because the run page is an async server
    page, which the render tests can't render (M28's limit). The card keeps the label short,
    "Reason (optional)", and the disclosure is the field's description, so screen readers read
    both.
  - Tests: `ui/tests/decision-view.test.ts` (4 node tests), `ui/tests/step-decision.render.test.tsx`
    (5, including markup shown as text), the card's description, and a `LiveRefresh` test that a
    plain `audit` event refreshes the page.
  - Verification: `make ui-check` (typecheck, 109 node and 60 render tests, build); `make check`
    4044 passed, 199 skipped; `make check-docs` 0 problems; all six benchmark groups identical.
    No Postgres code changed. Logs: `bench-results/m34-s3-*.txt`.
- S4: done 2026-12-04, awaiting the owner's review.
  - Docs: `docs/api.md` gains "Decisions and reasons (M34)" (the fields, which approval counts,
    who can read it, the closure codes, what reads the reason, and the integrity limits);
    `docs/demo-script.md`'s approvals bullet; threat row T60 naming eleven S1–S3 tests;
    `docs/roadmap.md`'s M34 row and the known-limits note on visibility and re-planning.
  - Manual check in the built-in browser, in-memory demo, signed in as Careful Co.'s alice with
    the run page open. bob rejected the legal step through the API with a two-line reason; the
    page showed "Rejected by" bob's id, the time and the reason, line break kept, without a
    reload. A second run waiting for legal was cancelled through the API; its step showed
    "Closed by GAWE: the run was cancelled." with no reason and no "Rejected by", without a
    reload.
  - Fixed here: the decision's `<figure>` kept the browser's 40px indent; its margin is now
    `0.25rem 0 0`.
  - Verification: `make ui-check` (typecheck, 109 node and 60 render tests, build); `make check`
    4044 passed, 199 skipped; `make check-docs` 418 references, 0 problems; all six benchmark groups identical.
    No Postgres code changed. Logs: `bench-results/m34-s4-*.txt`.
