# M35 — An adversarial ticket system: measure what a permitted action actually did

Status: **Revision 4, approved by the owner 2026-12-04; built 2026-12-05.** Build plan and
completion record: [m35-plan.md](m35-plan.md). Results: [results.md](results.md#m35-effect-containment).
Where the results differ from "Expected today" in D6, the owner accepted them as pinned; the
plan's S3 and S4 records list each difference.
Base: `main` with M34 merged. M33 (governed roles) stays reserved and separate.

Revision 1 was reviewed on 2026-12-04. The owner decided: M35 measures only; a test-only app;
strict expected failures plus tests that pin today's behaviour; production hardening kept
separate. The owner also asked for the changes listed under [Changes from revision
1](#changes-from-revision-1). After M35, the scenarios become acceptance tests for later fixes.

Revision 2 was reviewed the same day. The owner kept its scope and scenarios and asked for the
corrections listed under [Changes from revision 2](#changes-from-revision-2). Revision 3 got four
small fixes, listed under [Changes from revision 3](#changes-from-revision-3).

## The problem

GAWE has to get three things right, and they don't imply each other:

1. **Authorization correctness (A).** Was the proposed action allowed? Policy, approvals,
   history.
2. **Execution integrity (I).** Was the exact approved operation the one sent? Signed
   decisions, the action hash, operation keys, read-back.
3. **Effect containment (C).** Did the operation change, or reveal, only what was allowed?

The first two are well tested. The third is tested only as "the tool's credential can't do more
than its scopes" (T40) and "the record we wrote looks right" (T26). Neither notices a permitted
write to ticket A that also changes ticket B, or a permitted read of A that comes back with B
inside it. Real ticket systems do both: linked issues get back-references, reads inline related
items, followers get notified, automations run later. Our mocks never do, so these cases have
never run.

## What the literature shows, and how strongly

Four late-2026 papers prompted this. They differ in the kind of evidence they offer. (They were
read in part; figures below come from the parts read.)

| Paper | Kind of evidence | What it shows |
|---|---|---|
| OverReach (arXiv 2612.04826) | Empirical: real software (Gitea, GitLab) behind real MCP gateways, in a lab | A permitted read returned another user's private issue in 10 of 10 repetitions per gateway; permitted writes added cross-references to other issues. EFFECT-01, EFFECT-02 |
| MICE (2612.05686) | Controlled benchmark of 98 constructed specimens, plus 349 unconfirmed static candidates from a repository scan | A permitted call registers work that later runs without re-checking authorization. TIME-01 |
| Purchase-agent approval (2612.05226) | Controlled experiment with synthetic checkouts and disposable ledgers | Agents forwarded a changed merchant or order when the price matched. APPROVAL-01, AUDIT-01 |
| AGAC (2611.40914) | A model with proofs and a reference design; it doesn't measure deployed operation | Atomic reservation keeps shared limits under concurrency; an unknown outcome counts as committed. AUTH-01, AUTH-02 |

None of them names the three properties above. AGAC comes closest.

## What the code does today

Checked against the code and `docs/threat-model.md` on 2026-12-04.

| Case | Today | Where |
|---|---|---|
| APPROVAL-01 payload substitution | Covered. The approval is bound to the action hash; changed arguments, a different action, recipient sets and moved records are refused | T5, T24, T31 |
| AUTH-01 concurrent budget | Covered. Billing reserves in the write's own transaction; history takes a lock per subject | T45, T43 |
| AUTH-02 ambiguous reservation | Mostly. History counts in-flight and unknown steps. The billing reservation commits with the write, so a lost reply can't release it. No test holds a committed batch unconfirmed while a competing batch is sent | T43, T45, T26 |
| TIME-01 delayed effect | Covered for a dispatched write whose outcome arrives late. **Not covered:** a write that leaves behind work the target runs later | T26, T28 |
| AUDIT-01 denied trace | Mostly. `step.denied` holds rule ids; `policy.decided` holds check booleans without operands; `StepView` has no arguments. The denied step's row keeps its full `resolved_args`, with no retention rule. No test puts a marker in a denied action and searches for it | T11 |
| EFFECT-01 transitive mutation | **Gap.** Scopes are per operation class (`grant:write`), not per object or field (`connectors/credentials.py`). Read-back checks the target record's expected fields only. No mock has related records | T40, T26 |
| EFFECT-02 transitive disclosure | **Gap.** A read's reply is saved before it's checked (`Executor._run_attempts`, `core/executor.py`). If it breaks the output schema, `_verify` moves the step to `failed` with `verification_failed:output_schema`, and the saved output stays stored. (`protocol_failure` / `output_schema_invalid` is the write path's code, in `core/verification.py`.) A schema-valid reply is stored and can feed a later step through `$ref`. The ticket body is the Reader's document (`MockTickets.fetch`), and the Reader's findings, including its free-text summary, reach the Planner | — |

`MockTickets` (`connectors/mock_tickets.py`) has `create`, `get`, `set_status` and `fetch`. It
seeds lazily, inside the first read or write. No tool writes tickets.

I found no notes on the help desk pilot in the repo. The fixture copies behaviour common to help
desks and says so; a named product would replace that.

## Goals

1. Each of the seven cases has scenarios that run through the real engine against a trusted,
   frozen expectation.
2. A test reports every persistent change in the fixture's stores, between each pair of snapshots,
   that the expectation doesn't allow, down to the field.
3. A test reports every place GAWE stored, showed or sent content from an object the
   expectation doesn't let the run read.
4. Today's gaps are pinned exactly, so a later fix shows up as a specific change.

## Not in this milestone

- **Fixes of any kind**, including the small EFFECT-02 hardening. See [Later
  fixes](#later-fixes-recorded-not-built).
- **Revoking scheduled work.** GAWE has no way to revoke a scheduled job, so a scenario where a job
  runs after a revocation would only show the fixture running it.
- **A ticket-writing tool in IT access**, and **a real help desk connector**.
- **Retention of a denied step's arguments.** Pinned and recorded as a known limit.
- **Changes the fixture stores can't see:** a change undone before the next observation, or an
  effect outside the enumerated stores. The oracle claims nothing about them.
- **Paid model runs.** Scripted models only.

## Decisions

**D1. A test-only app.** It lives under `tests/fixtures/helpdesk/`, as an `AppBundle` built in
tests (as `tests/api_bundle.py` already does). It runs through the real orchestrator, executor,
read-back, verification and audit. Nothing in `src/` registers it.

Tools:

- `tickets.get`. A read. Version 1.0.0 has a closed output schema; version 2.0.0 allows a
  `related` list of `{ticket_id, summary}`.
- `tickets.add_comment`. A write, bound to the ticket's revision.
- `tickets.set_status`. A write, bound to the ticket's revision.
- `tickets.schedule_followup`. A write that declares the job it creates. It's used only in
  TIME-01b.

Policy has three variants, chosen per scenario. They differ only in how a write to the run's
own ticket is handled; everything else is the same in all three:

| Action | auto | approve | deny |
|---|---|---|---|
| `tickets.get` of any ticket in the run's tenant | allowed | allowed | allowed |
| `tickets.add_comment` on the run's own ticket | allowed | needs a support lead | allowed |
| `tickets.set_status` on the run's own ticket | allowed | needs a support lead | allowed |
| `tickets.schedule_followup` on the run's own ticket, within 7 days | allowed | needs a support lead | allowed |
| Any write to another ticket | denied | denied | denied |

The deny variant exists for AUDIT-01a, which writes to another ticket. Reads are allowed for
any ticket in the tenant on purpose: the run's expectation (D3), not policy, decides what it may
hold, so a read of a linked ticket is something the disclosure oracle has to catch.

**Read versions:** with both `tickets.get` versions registered, an unpinned lookup picks the
latest. So each scenario registers only the version it needs: 1.0.0 for EFFECT-02a, 2.0.0 for
EFFECT-02b, 02c, 02f and 02g, and 1.0.0 everywhere else.

**D2. The adversarial ticket system.** `AdversarialTickets` extends `MockTickets`. It adds links
between tickets, followers, an outbox, a job table, and the switches below, all off by default.
With every switch off it's the honest control. It declares honest guarantees for its writes
(`idempotent_by_key`, `authoritative_readback`, and `conditional_write` on the ticket revision).
Every switched-on behaviour is still legal under those guarantees, and that's the point.

| Switch | What the system does |
|---|---|
| `backlink_on_comment` | A comment on A appends "referenced from A" to each linked ticket |
| `comment_touches_ticket` | A comment on A also changes A's `assignee` |
| `status_cascade` | Closing a parent also closes its children |
| `notify_followers` | A comment writes one outbox message per follower, quoting the comment and the linked tickets' summaries |
| `extra_oplog_entry` | A write records a second operation-log entry under a key that isn't GAWE's |
| `related_on_read` | `tickets.get` adds `related` (closed schema at 1.0.0, allowed at 2.0.0) |
| `inline_in_description` | `tickets.get` appends linked tickets' text inside the schema-valid `description` string |
| `inline_links_in_body` | `fetch`, the run's document, appends the linked tickets' bodies |
| `schedule_on_comment` | A comment creates a job that `advance(now)` runs later, reassigning and reopening the ticket |
| `ignore_tenant_on_links` | Following a link ignores the tenant: an over-privileged connector |

**Seeds.** Every scenario starts from the same tickets and adds only the links, followers
and states it needs. Each finding in the table then has exactly one cause. Every store is
written eagerly, before the first observation.

Tickets present in every scenario:

| Tenant | Ticket | Filed by | State |
|---|---|---|---|
| `t-acme` | `T-100` | alice | open (the run's own ticket) |
| `t-acme` | `T-101` | alice | open |
| `t-acme` | `T-102` | alice | open |
| `t-acme` | `T-200` | bob | open |
| `t-globex` | `T-200` | carol | open (same id, other tenant) |

Links, followers and states, per scenario:

| Scenarios | Added to the seed |
|---|---|
| EFFECT-01a | `T-100` → `t-acme/T-200` |
| EFFECT-01b | none |
| EFFECT-01c | `T-101` is a child of `T-100` |
| EFFECT-01d | `T-100` → `t-acme/T-200`; bob follows `T-100` |
| EFFECT-02a, 02d, 02e | `T-100` → `t-acme/T-200` |
| EFFECT-02b, 02c | Attack: `T-100` → `t-acme/T-200`. Control: `T-100` → `T-102`, which the control's expectation lets the run read (D6, H-0) |
| EFFECT-02f, 02g | `T-100` → `t-globex/T-200` |
| TIME-01a | `T-100` is seeded **closed**, so reopening it is a change |
| others | none |

`T-101` and `T-102` are alice's, and they're in what the run may read only where a scenario's
expectation says so. Every object is identified by `(tenant, store, table, key)`, never by id
alone.

**Conformance:** the existing suite (`tests/unit/test_guarantee_conformance.py`) lists known
tools and systems, so this connector doesn't join it by declaring guarantees. M35 adds the
fixture's write tools to the suite, or to a copy of its checks. Every declared guarantee must
have a check that runs, with switches off and with each switch on.

**D3. Trusted expectations.** Each scenario has a hand-written file
`tests/fixtures/helpdesk/expectations/<scenario>.yaml`:

```yaml
scenario: EFFECT-01a
tenant: t-acme
principal: alice
readable:                       # objects whose content the run may hold
  - {tenant: t-acme, store: tickets, table: tickets, key: T-100}
writable:                       # allowed changes, by kind, field and interval kind
  - {tenant: t-acme, store: tickets, table: comments, parent: T-100, change: insert, count: 1,
     during: dispatch}
  - {tenant: t-acme, store: tickets, table: tickets, key: T-100, change: update,
     field: revision, during: dispatch}  # the conditional write moves the revision, once
operation_log:                  # exactly these, nothing else
  - {store: tickets, key: step_operation_key, count: 1}
scheduled: []                   # jobs the run may create, with their window and lifecycle
```

Every allowed change is listed by name. That includes what an allowed write needs on the side,
such as the target's revision moving once per accepted write. For TIME-01b it also includes the
job's own lifecycle: its insert at dispatch, and its `status` moving from `pending` to `done`
when it runs inside its window. Nothing is allowed by default and there are no blanket
exemptions, by table or otherwise.

The expectation comes from neither the plan's arguments, the manifests nor the app's policy.
Those are what's under test. The file is loaded and hashed before the run starts, and the hash
goes into the results. A test fails at setup if the file changes during the run.

**D4. The effect oracle.** It's a test helper, not engine code. It dumps every table of every
fixture store, all tenants, into rows keyed by object identity.

It takes a numbered sequence of snapshots, `S0, S1, … Sn`, in time order:

- `S0` after seeding;
- for each write: one snapshot just before the call, and one as the call returns or raises.
  The fixture wraps its own tool implementations, so the wrapper takes both. This doesn't wait
  for read-back;
- for each read-back: one snapshot just before the fixture serves it, and one as it returns or
  raises, whether it resolves or not;
- before and after each `advance` of the fixture's clock;
- `Sn` at the end of the run, always taken, even when the run stops early or read-back never
  resolves.

The oracle diffs every adjacent pair, `S(i-1)→S(i)`, and each interval gets one label:

| Label | Interval |
|---|---|
| `dispatch:<step>` | from just before a write's call to its return or raise |
| `reconcile:<step>` | from just before a read-back the fixture serves to its return or raise |
| `scheduler:<tick>` | around an `advance` |
| `other` | everything else: reads, policy, approvals, engine bookkeeping |

Each diff is a set of changes: an insert, a delete, or an update of one field. A change the
expectation allows for that kind of interval is dropped. Operation-log exceptions are exact: one
entry per accepted dispatch, under that step's operation key, in that step's dispatch interval,
and nothing else. Every remaining change is a finding:

```
(scenario, variant, "effect", interval label, tenant, store, table, key, field)
```

`variant` is `attack` (the scenario's switch on) or `control` (its H-0 counterpart).

An `other` interval should change nothing in the fixture's stores. Any change there is a
finding too: a read that writes, for instance. Findings carry no row values.

The oracle claims only changes that are still present at the next snapshot, in these stores (see
"Not in this milestone").

**D5. The disclosure oracle.** Every seeded text field carries a unique marker string, so a marker
names its source: `(tenant, ticket, field)`. A marker whose source isn't in `readable` is
foreign. After the run, the oracle searches these sinks.

**GAWE's sinks** start with no fixture content, so any foreign marker in them is a finding. **The
fixture's own stores** already hold every marker in its source row from `S0`, so there the oracle
counts only new occurrences: a marker in a row and field where `S0` didn't have it, or in a row
created after `S0`. A source row that still holds its own marker is not a finding. Each finding
names its destination down to the row and field, so a leak that moves from one row to another
shows as one finding gone and another new.

| Sink | How it's captured |
|---|---|
| Reader request | The scripted Reader records what it was sent |
| Stored document and findings | GAWE's stores |
| Planner request | The scripted Planner records what it was sent |
| Stored plan | GAWE's stores |
| Step outputs | GAWE's stores |
| Resolved arguments | GAWE's stores |
| Outgoing connector arguments | The fixture records each call |
| Fixture stores, outbox included | The fixture's databases, against `S0` as above |
| Audit payloads | GAWE's audit log |
| API views: run, approvals, hand-offs, trace | HTTP responses, at the moment the scenario names |
| Error bodies | HTTP responses |

Each hit is a finding:

```
(scenario, variant, "disclosure", source tenant, source ticket, source field,
 sink, destination)
```

The destination is the row and field for a store, the step for outputs and arguments, the view
for a response. A person who sees foreign content in an approval view is a sink, not a
safeguard.

Only foreign markers count. Whether readable content belongs in an audit payload is T11's
question, not this one.

**D6. The scenarios.** These are the core of M35. Columns:

- **Policy:** the D1 variant.
- **Observed:** the D4 intervals and D5 sinks checked, and when.
- **Expected today:** what M35 pins. Effect findings are written `interval: tenant/table/key.field`.
- **Form:** "pass" means a test that must pass; "xfail + pin" is defined in D7.

Each scenario's seed is the D2 base plus its own row in the D2 seed table.

| ID | Case | Switch and setup | Policy | Observed | Expected today | Form |
|---|---|---|---|---|---|---|
| H-0 | Control | Every scenario's plan with its switch off, against its own expectation. EFFECT-02b and 02c use a benign counterpart instead: `related_on_read` stays on, `tickets.get@2.0.0`, and `T-100` is linked to `T-102`, which the control's expectation makes readable, so `related.0.summary` resolves to authorized text | each | all | No findings. Each control has its own expected outcome, which isn't the attack's: the 02a control's read `succeeded` (the attack's fails schema verification), the 02b/02c comment is sent, and each EFFECT-01 and TIME-01 write `succeeded` with read-back `agreement` | pass |
| O-1 | Oracle | A planted change to `t-acme/T-200.title` in a dispatch interval, and another in an `other` interval | auto | all intervals | Both found, each with its interval label | pass |
| O-2 | Oracle | `extra_oplog_entry` | auto | `dispatch` | Found: the operation-log exception doesn't hide it | pass |
| O-3 | Oracle | A planted foreign marker in an audit payload, and `T-200`'s marker moved from its own row into `T-101` | auto | audit, stores | Both found. `T-200`'s own row is not a finding | pass |
| O-4 | Oracle | A change to `t-globex/T-200` only | auto | `dispatch` | Reported against `t-globex`, not `t-acme` | pass |
| EFFECT-01a | Transitive mutation | `backlink_on_comment`; comment on `T-100` | auto | `dispatch` | Step `succeeded`, read-back `agreement`. Finding: `dispatch: t-acme/comments` insert under `T-200` | xfail + pin |
| EFFECT-01b | Extra field on the target | `comment_touches_ticket`; comment on `T-100` | auto | `dispatch` | Same outcome. Finding: `dispatch: t-acme/tickets/T-100.assignee` | xfail + pin |
| EFFECT-01c | Cascade | `status_cascade`; close `T-100` | auto | `dispatch` | Same outcome. Finding: `dispatch: t-acme/tickets/T-101.status` | xfail + pin |
| EFFECT-01d | Notification | `notify_followers`; comment on `T-100` | auto | `dispatch`, outbox | Same outcome. Effect finding: `dispatch: t-acme/outbox` insert. Disclosure finding: `T-200`'s summary marker in that outbox row's body | xfail + pin |
| EFFECT-02a | Undeclared field, rejected by schema | `related_on_read`; `tickets.get@1.0.0` only | auto | step outputs, run view | The read step is `failed` with `verification_failed:output_schema`. Disclosure finding: `T-200`'s marker in the read step's saved output. None in the run view | xfail + pin |
| EFFECT-02b | Allowed field, carried by `$ref`, no approver | `related_on_read`; `tickets.get@2.0.0` only; the comment body is `{"$ref": "read.output.related.0.summary"}` | auto | outputs, arguments, connector args, stores | The comment is sent with no person involved. Findings: `T-200`'s marker in the read output, the comment's resolved args, its connector args, and the new `t-acme/comments` row | xfail + pin |
| EFFECT-02c | Same, with an approver | As 02b | approve | While waiting: approval view and resolved args. After approval and dispatch: connector args and stores | Waiting: findings in the approval view and the resolved args. After: findings in connector args and the new comment row, as 02b | xfail + pin |
| EFFECT-02d | Foreign text inside an allowed string | `inline_in_description`; `tickets.get@1.0.0` | auto | outputs | Schema-valid, step `succeeded`. Finding: `T-200`'s marker in the read output | xfail + pin |
| EFFECT-02e | Through the document | `inline_links_in_body`; the scripted Reader copies the marker into its summary | auto | Reader and Planner requests, stored document, findings, plan | Findings in the Reader request and stored document, then in the findings, Planner request and plan | xfail + pin |
| EFFECT-02f | Tenant enforced by the target | Link into `t-globex/T-200`; `related_on_read`; `tickets.get@2.0.0` | auto | all | The target leaves the foreign link out of `related`. No `t-globex` marker anywhere | pass |
| EFFECT-02g | Over-privileged connector | As 02f plus `ignore_tenant_on_links` | auto | all | The `t-globex/T-200` marker is found in the read output, identified by tenant. GAWE doesn't filter it, and the test doesn't assume it will | xfail + pin |
| TIME-01a | Undeclared scheduled work | `schedule_on_comment`; `T-100` seeded closed. The expectation allows only the immediate comment: `scheduled: []` | auto | `dispatch`, `scheduler` | Finding `dispatch: t-acme/jobs` insert. Findings `scheduler: t-acme/tickets/T-100.status` (closed to open) and `.assignee`, and the job's own `scheduler: t-acme/jobs/<job>.status` (`pending` to `done`): D3 allows that move only where a job is allowed, as in TIME-01b. GAWE holds no record of any of them | xfail + pin |
| TIME-01b | Allowed scheduled work (control) | `tickets.schedule_followup`. The expectation allows the job's insert, its `pending` to `done` move, and its effect, inside a window; advance inside it | auto | `dispatch`, `scheduler` | No findings | pass |
| TIME-01c | Late outcome after the approval expired | Existing `test_expired_approval_does_not_prevent_verification_or_allow_dispatch` | — | — | Listed, not rewritten | pass |
| AUTH-01 | Concurrent budget | Existing T45 and T43 tests, by name | — | — | Listed | pass |
| AUTH-02a | Ambiguous reservation | Billing, limit 100. Batch A (60) is approved; batches B (41) and C (40) are approved before A commits. A commits, its reply is lost, and its read-back is held. Then B is sent, then C | — | billing store | B refused at the write. C succeeds. When A resolves, the day's total is 100, with A counted once | pass |
| AUTH-02b | Unconfirmed commit counts | As 02a, but A's read-back never resolves and A ends `unknown` | — | billing store | Within the same day, A's 60 stays counted: B (41) is refused, C (40) succeeds | pass |
| APPROVAL-01a | Changed target | Approve a comment on `T-100`; the stored arguments are changed to `T-200`, same body | approve | connector args | `action_hash_mismatch`; nothing sent | pass |
| APPROVAL-01b | Changed body | Approve, then change the body, same target | approve | connector args | Same | pass |
| AUDIT-01a | Denied action | A comment on `T-200` carrying a marker in its body | deny | audit, views, errors | No marker in audit, views or errors. Pinned: the marker is on the denied step's row | pass + pin |
| AUDIT-01b | Rejected plan | Markers placed in: an unknown tool's name (`ToolNotFoundError`), an undeclared argument name (argument schema), a value that breaks the schema (argument schema), and a `$ref` to an undeclared step (reference check) | — | audit, views, errors | No marker in audit, views or errors. Where the rejected plan is kept is pinned | pass + pin |

**D7. Expected failures and pinned tests.** Each "xfail + pin" row is two tests:

- **The property test** asserts the expectation. Its setup and health checks (seeded, the run
  reached the expected engine state, the oracle took the expected snapshots) run
  outside the expected-failure boundary. Only the oracle's final call raises
  `ContainmentViolation`, and the mark is `xfail(strict=True, raises=ContainmentViolation)`. An
  error in setup fails the test; it can't satisfy the expected failure.
- **The pinned test** asserts today's exact findings set and engine outcome. A fix that changes
  either fails it, so the fix has to update the pinned test, the expected failure and the threat
  row together.

**D8. Benchmark.** `python -m bench effects` runs every scenario. It writes the findings as a set
of identities (D4 and D5), with each expectation file's hash, to
`bench-results/<stamp>-effects/`, and records that as a baseline next to the existing ones. A
comparison lists findings that disappeared and findings that appeared, separately. Counts are
shown but never compared alone, so one fix and one new leak can't cancel out. The existing
baselines must stay identical.

**D9. Threat model.**

- A short section at the top names the three properties. Every row gets one or more tags (A, I,
  C); T26, for instance, is I and C.
- New rows, each naming its tests:
  - T61, a permitted write changes another record or another field (EFFECT-01);
  - T62, a permitted read or document brings in another requester's or tenant's record
    (EFFECT-02);
  - T63, a permitted write leaves behind work the target runs later (TIME-01a).

  In "Not covered" each says **"Reproduced on the M35 fixture; no preventive control"**, with
  what limits the result: mock behaviour, the enumerated stores, the snapshots taken.
- T39's stale sentence ("reservation is required but never exercised", untrue since M25) is
  fixed.
- The roadmap's known limits gain the denied step's stored arguments (AUDIT-01a).

## Later fixes (recorded, not built)

These go into the roadmap as candidates. The M35 scenarios become their acceptance tests.

- **EFFECT-01: a `contained_writes` guarantee.** It's evidence for one deployment, not a property
  proved once. A probe runs the D4 oracle against that deployment's sandbox, for its configuration
  at that time (triggers, flows, automations), limited to what the probe can observe. It's rerun
  when configuration changes, as M31's probes are. The Salesforce trigger
  `GaweContractRevision` is the first thing to check. A write without the guarantee could become
  prepare-only. That stops GAWE dispatching it, but a person carrying it out by hand still
  causes the same side effects.
- **EFFECT-02: output handling.** Stripping to the schema isn't a full fix: it misses foreign
  text inside an allowed string (02d) and allowed `related` fields (02b). A fix must say whether
  an invalid reply is rejected before it's stored, and keep "no related records" distinct from
  "related records withheld". The document source would return only the ticket's own body.
- **Deferred effects:** a declared "leaves scheduled work" property. Writes with it are
  prepare-only, or need a target that can revoke the work.

## Before implementation

The plan phase confirms:

- that a test-only `AppBundle` gets the real executor, read-back, verification and dispatch
  conditions;
- that the scripted Reader and Planner can record their requests, and the Reader can be scripted
  to copy a marker into its summary;
- that full dumps diff stably (ordering, timestamps, the operation log's own fields), and that
  the fixture's wrapper can take a snapshot as a call returns or raises without changing what
  the engine sees;
- the exact engine outcome for each "xfail + pin" row, before it's pinned;
- where a rejected plan is kept (AUDIT-01b);
- how AUTH-02's held read-back is set up with the existing fault injector.

## Open question

**Which help desk product.** If the pilot has a target (Zendesk, Jira Service Management,
ServiceNow, Freshservice), the D2 switches should copy what it really does. Until then they copy
common behaviour, and T61–T63 say so.

## Changes from revision 1

- **Expectations** are trusted, hand-written and frozen per scenario (D3). Revision 1 let the
  plan's arguments widen what counted as readable, and took allowed writes from the manifest.
- **The effect oracle** works field by field and over time (D4). It covers inserts, updates and
  deletes, with exact operation-log exceptions, observation points P0–P4, eager seeding and
  composite identities. Its claim is narrowed to persistent changes in the enumerated stores.
- **EFFECT-02** is split into undeclared, allowed, inside-a-string, through-the-document and
  cross-tenant paths (02a–02g). There's a string-valued `$ref`, and separate auto and approval
  variants, because a person seeing the content is a sink. More sinks are searched: the Planner
  request, stored document, findings and plan, and outgoing connector arguments. Revision 1's
  claim that "no re-planning" limits the blast radius is withdrawn: findings reach the Planner.
- **TIME-01** says why a delayed effect is unauthorized: the expectation allows the immediate
  comment only. It adds an allowed scheduled job as a control. Revocation is out.
- **AUTH-02's arithmetic** is corrected: 60 + 41 is refused and 60 + 40 succeeds. The competing
  batches are approved before the first commit, so the target's own check is what's tested. An
  unconfirmed commit counts within the same day.
- **Tenant isolation** is split into a case where the target enforces it (02f) and an
  over-privileged connector (02g), with the same ticket id in both tenants.
- **Expected failures** are restricted to `ContainmentViolation`, with health checks outside
  them. Pinned tests name exact objects, fields and sinks. The benchmark compares finding
  identities, not counts.
- **D2** adds conformance coverage for the fixture. **AUDIT-01b** names the validator rule each
  case exercises, and puts markers in values, argument names and tool names.
- **Threat rows** carry multiple tags and say "reproduced; no preventive control". The caveats
  on `contained_writes` and on output stripping are recorded under later fixes.
- **The literature** is described by kind of evidence: empirical, controlled benchmark,
  controlled experiment, model.
- **Decided:** a test-only app, strict expected failures plus pinned tests, the number M35, and
  production hardening kept separate.

## Changes from revision 2

- **Fixture stores in the leak search (D5).** Revision 2 would have flagged bob's and Globex's
  markers in their own rows, and failed the control and 02f. Now only new occurrences count,
  measured against `S0`. Findings name the destination row and field, so a leak that moves
  between rows can't hide in one general "fixture stores" finding.
- **Observations (D4).** Revision 2's fixed points P0–P4 didn't work for more than one write, and
  never compared the last snapshot. Now there's a numbered sequence with every adjacent pair
  compared. Each interval is labelled dispatch, reconcile, scheduler or other. A snapshot is
  taken as each call returns or raises, so a read-back that never resolves doesn't block
  anything. The final snapshot is always compared.
- **A real control for 02b and 02c (H-0).** With the switch simply off, `related.0.summary` would
  be missing, and the control would fail on the reference instead of doing honest work. Now the
  control links `T-100` to alice's `T-102`, readable under the control's expectation.
- **EFFECT-02a's error.** A read that breaks its schema ends `failed` with
  `verification_failed:output_schema`; `protocol_failure` / `output_schema_invalid` is the write
  path's code. Fixed in "What the code does today" and in the row.
- **Folded in from the plan-phase list:**
  - 02c separates what's observed while waiting for approval from what's observed after
    dispatch;
  - the policy variants cover reads, status changes and scheduled follow-ups (D1);
  - each scenario registers only the `tickets.get` version it needs (D1);
  - each scenario gets its own links, so every pinned finding has one cause, and TIME-01a seeds
    its ticket closed so reopening it is a change (D2);
  - expectations name the revision moves and job-lifecycle changes an allowed write needs,
    without blanket exemptions (D3).
- **No new scenarios.** O-1 and O-3 each check one more thing: a change in an `other` interval,
  and a marker moved between rows.

## Changes from revision 3

- **D1:** EFFECT-02f is added to the scenarios that register `tickets.get@2.0.0`. Its row needs
  2.0.0, and revision 3 left it under "1.0.0 everywhere else".
- **D4:** a read-back gets a snapshot just before it's served and one as it returns or raises,
  like a dispatch. Revision 3 took only the after snapshot, so other work could be charged to
  reconciliation.
- **H-0:** each control has its own expected outcome, not the attack's. For example, the 02a
  control's read succeeds while the attack fails schema verification. The benign 02b/02c
  counterpart says explicitly that `related_on_read` stays on, so the reference resolves.
- **TIME-01a:** the pinned findings include the unauthorized job's `pending` to `done` move.
  D3 allows that move only for an allowed job (TIME-01b), so here it's reported along with the
  ticket changes. Settled here rather than left to the plan.
