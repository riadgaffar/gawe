# M34 — Show the requester what was decided and why

Status: **Revision 3, approved by the owner 2026-12-04; built and verified 2026-12-04** (S1–S4 in
[m34-plan.md](m34-plan.md)), with the refinements in [Changes from revision
2](#changes-from-revision-2).
Base: `main` after the M32 follow-ups. M33 (governed roles) stays reserved and separate.

Revision 1 was reviewed on 2026-12-04. The owner chose visibility A, optional reasons and a
separate milestone, and asked for the changes listed under [Changes from revision
1](#changes-from-revision-1).

## The problem

When bob rejects one of alice's steps, he can type a comment. Alice never sees it. Her run page
shows the step as `rejected`, the steps after it as not run, and nothing about who decided, when
or why. The same is true when he approves: the run page doesn't say who approved a step.

This isn't a decision anyone made. No design, plan or roadmap item says who should read an
approval's comment. It is input only.

## What the code does today

- `POST /v1/approvals/{id}/decision` takes `{decision, action_hash, comment?}`; `comment` is at
  most 2000 characters (`src/gawe/api/app.py`, `DecisionBody`).
- The comment is stored on the approval row with `decided_by` and `decided_at`
  (`ApprovalRecord` in `src/gawe/core/approvals.py`, `src/gawe/db/approval_store.py`).
- The audit event `approval.decided` keeps only `comment_sha256`: "The comment may be sensitive;
  the log keeps only its hash" (`src/gawe/core/approvals.py`).
- The step trace (`src/gawe/api/trace.py`) checks a **person's** decision, comment included,
  against its `approval.decided` event. It skips decisions by `gawe.system`, and it runs only when
  the trace is asked for, not when a run page is built.
- No response returns the comment. `StepView` has no decision fields. `ApprovalView` has
  `decision` and `decided_by` but no comment. The inbox lists open approvals only.
- The system rejects approvals too, as `gawe.system`, with a fixed reason stored as the comment
  and an `approval.closed` audit event `{approval_id, step_id, reason}`:
  - `run_{status}` when a run ends with approvals still open (`Orchestrator._finish`, and
    `run_cancelled` on cancel). A run ends as `completed`, `failed`, `cancelled`, `denied` or
    `unknown`.
  - `recipient_snapshot_superseded` when a newer snapshot of a step replaces a pending one.
- Which approvals belong to a step: Postgres `for_step` joins the step to the run's
  **current plan** (`_CURRENT_STEP`), so approvals from an older plan aren't returned. The memory
  store's `for_step` matches run and step id only.
- `ApprovalService.state_for` takes the latest request for the step's current `action_hash` and
  reports it as approved, rejected, expired or pending.
- A rejected step is final, and the steps that depend on it don't run.
- Who can read a run: every person in the tenant; a script only its own runs, in both the
  detail and the list (M32). The UI shows people as user ids everywhere; the API returns no
  display names (a known limit in the roadmap).

## Goals

1. Alice's run page says, for each step that went to a person: approved or rejected, by whom,
   when, and the reason if one was given.
2. Approvals the system closed say so, in words, and never look like a person's rejection.
3. Bob knows, when he types it, who will read his reason.

## Not in this milestone

- **Notifications** (email, Slack) to the requester. A roadmap candidate.
- **Re-planning around a rejection.** GAWE does not feed reasons into its models or policy (D4).
- **Editing or deleting a comment** once the decision is recorded.
- **Approval history.** The run page shows the decision that counts now, not earlier requests.
- **Display names.** People stay user ids, as everywhere else in the UI (D6).
- **Policy denials.** They already show their rule ids.

## Decisions

**D1. What the run shows.** `StepView` gains `decision`:

```
decision: {
  outcome: "approved" | "rejected",
  decided_by: str,              # a user id, or "gawe.system"
  decided_at: datetime,
  comment: str | null,          # a person's reason; always null for the system
  closed_because: str | null    # the system's reason code; always null for a person
} | null
```

It is set only when `state_for`'s rule gives a decided request: the latest request for the step's
current `action_hash`, from the step's approvals as `for_step` returns them today. If that latest
request is still open, `decision` is null, even when an older request for the same hash was
decided. So:

- an older plan's approvals never show (Postgres filters them; see D7 for the memory store);
- a superseded snapshot never shows: its request has another `action_hash`. It is not displayed
  anywhere in this milestone;
- a re-requested approval shows nothing until the new request is decided.

**D2. Who can read the reason: everyone who can read the run** (owner's choice, option A). That is
every person in the tenant, and a script for its own runs only. There is no new access rule.

**D3. System closures are shown as closures.** Text for each code:

| `closed_because` | Shown as |
|---|---|
| `run_cancelled` | Closed by GAWE: the run was cancelled. |
| `run_failed` | Closed by GAWE: the run failed. |
| `run_denied` | Closed by GAWE: the run was denied by policy. |
| `run_unknown` | Closed by GAWE: the run ended with an unknown result. |
| `run_completed` | Closed by GAWE: the run ended. |
| anything else | Closed by GAWE because the run ended. |

`recipient_snapshot_superseded` never reaches this table (D1). The UI never says "Rejected by" for
`gawe.system`, and the API keeps the code in `closed_because`, never in `comment`, so a script
can't mistake it for a person's words.

**D4. GAWE does not feed reasons into its models or policy.** The reason is read from the approval
store only to build `StepView` and `ApprovalView`. It isn't added to the run record, the Reader's
or Planner's inputs, policy inputs or run events. Scripts that read their runs get the reason;
what they do with it is outside this guarantee.

The Reader and Planner run once per run, at planning, before any step can wait for approval, so
no model call follows a decision in the same run. The test therefore covers where a reason could
travel next:

1. Run A: a step approved with a distinctive reason, then a later step whose policy is evaluated.
2. Run B, in the same tenant: the same tool and subject, so its policy reads run A as history
   (M24), with its Reader and Planner calls recorded.

The test first asserts the fixture did its job: at least one policy evaluation in A after the
decision, and in B at least one model call and one history read that includes A. Only then does
it assert the reason is absent from all of those inputs and from every event payload of A and B.

**D5. Audit and integrity: unchanged log, honest claims.** No new audit event. The trace check is
extended to system closures: a `gawe.system` rejection must match an `approval.closed` event with
the same `approval_id`, `step_id` and `reason` equal to the stored comment. After that, the trace
detects a changed reason for both people and the system.

Limits, stated in `docs/api.md`: the run page shows the stored text without re-checking it; the
check runs when the step trace is requested.

**D6. Who decided, shown as a user id**, as the UI shows people everywhere else ("Rejected by
`<user id>`"). Display names are a separate change across the UI.

**D7. `for_run`, with the same results as `for_step`.** The approval store gains
`for_run(run_id)`, so the run view makes one query instead of one per step. Its contract: grouped
by step id, it returns exactly what `for_step` returns for each step. Postgres keeps the
current-plan join. **Required outcome, in both stores: an older plan's approvals never appear.**
Matching `for_step` is the means, not the definition. Planning found that the engine never
re-plans (every run has plan version 1) and that memory-store steps carry no plan version, so no
path can show an older plan's approval today. Postgres's join is tested with a second plan written
in SQL; the memory store would need plan versions before re-planning is ever added (a known-limits
note).

**D7a. Live update.** An open run page shows a decision without a reload. The chain already exists:
a decision writes `approval.decided`, a closure `approval.closed`; the run's event stream sends
every audit event; the page refreshes its data on any `audit` event (`LiveRefresh`). It is tested
in two automated parts and one manual check (see Tests). A browser test across pages would need a
new tool (Playwright), which is out of scope.

**D8. Bob is told who will read it, and where to find it again.** The field becomes "Reason
(optional). Visible to everyone who can access this run, including authorized API clients."
`ApprovalView` gains `comment` for completeness. Bob rereads his reason on the run page: the inbox
still lists open approvals only.

**D9. Shown as plain text.** React escapes it; line breaks are kept (`white-space: pre-wrap`); no
links or Markdown; at most 2000 characters, shown in full. It is labelled as the person's words.

**D10. Comments already stored.** No cutoff and no migration: comments recorded before M34 become
visible on their runs, though their authors weren't told. That is acceptable only because every
GAWE database today is development, demo or test data. The owner confirms this before
implementation. A deployment with real decisions before M34 would need a cutoff instead: show
comments only for decisions after a recorded date.

**D11. Docs and threat model.** `docs/api.md`: the new fields, who can read them, the closure
codes, and D5's limits. `docs/demo-script.md`: the approvals bullet says the requester sees the
reason. A threat-model row, "an approver's reason leaks or misleads", covers who can read it (D2),
system closures shown as closures (D3), the model and policy boundary (D4), and tampering caught
by the trace (D5), each naming its test.

## Tests

- **Shown:** a rejected step with a comment shows outcome, decider, time and comment to alice and
  to another person in the tenant. An approved step without a comment shows `comment: null`.
- **Access:** a script reads the reason on its own run. A same-tenant script gets `404` for
  someone else's run in the detail and doesn't see it in the list. Another tenant gets `404`.
- **Which request:** an older decided request followed by a newer pending request for the same
  hash shows `decision: null`. An approval from an older plan doesn't show (Postgres). A
  superseded snapshot's closure doesn't show.
- **Closures:** each `run_*` code shows its text, and an unknown code shows the fallback. A system
  closure has `comment: null` and is never rendered as "Rejected by".
- **Boundary (D4):** runs A and B above. The fixture's own assertions (a later policy evaluation in
  A; a model call and a history read of A in B) come first; then the reason is in none of them and
  in no event payload.
- **Live update (D7a):** an API test opens the run's event stream, decides as bob, and receives the
  `approval.decided` event; cancelling a run with an open approval sends `approval.closed`; the run
  view fetched afterwards shows the decision and reason, or the closure. A `LiveRefresh` render test
  shows a plain `audit` event triggers a refresh. Manual check in the verify phase: alice's run page
  open in a browser shows bob's rejection and reason, and a closure, without a reload.
- **Integrity (D5):** the trace passes for a person's decision and for a system closure, and fails
  when either's stored reason is changed.
- **Store:** contract tests that `for_run` grouped by step equals `for_step` for every step, in
  both stores; in Postgres, a run given a second plan never shows the older plan's approvals.
- **UI:** rendered run-page tests for rejected-with-reason, approved-without-reason and
  closed-by-system. The reason renders as text, not HTML. The card's label says who can read it.

## Before implementation

The owner confirms that every existing GAWE database holds only development, demo or test data
(D10).

## Changes from revision 1

1. `for_run` keeps the current-plan filter by matching `for_step` exactly (D7). A test covers an
   older decided request followed by a newer pending one (D1, Tests).
2. All system closure codes have defined text and a fallback, and are never shown as a person's
   rejection (D3). The superseded-snapshot wording, which contradicted D1, is removed.
3. The integrity claim is narrowed: the trace now also checks system closures, and its limits are
   stated (D5).
4. The model boundary is tested with an approved step and later execution, and worded as "GAWE
   does not feed reasons into its models or policy" (D4).
5. Comments already stored: retrospective visibility accepted only for dev, demo and test data,
   with the owner's confirmation (D10).
6. People shown as user ids (D6); the disclosure wording matches D2 (D8); Bob rereads on the run
   page (D8); script access tests for detail and list (Tests).

## Changes from revision 2

1. The model-boundary test can't rely on a model call after the decision in the same run, because
   none happens there. It uses a later policy evaluation in the same run and a second run whose
   models and history read the first, and asserts the fixture did that before checking for the
   reason (D4).
2. Live update is an explicit requirement with its own tests: the event stream, the page's refresh
   on audit events, and a manual browser check (D7a).
3. "An older plan's approvals never appear" is the required outcome for both stores (D7).
