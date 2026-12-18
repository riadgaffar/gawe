# How long authority lasts in a run: options

Status: **Decided by the owner on 2026-12-13: the original authorization as a ceiling.** The
decision and its row-by-row consequences are in [Decision](#decision); the rest of the record
is the options and evidence it was decided from, unchanged. Written at the end of M38
(2026-12-13), as [m38-design.md](m38-design.md) D7 sets out. M39 changes GAWE to match. The
rows the decision marks as wrong get new expected outcomes in M39, while M38's own observations
stay frozen as evidence; the comparison of the two is M39's acceptance test
([How M39 uses this](#how-m39-uses-this)).

The evidence is M38's catalogue: 25 scenarios run through the real API on Postgres, and five
references to existing tests. Each row, what it observed and its disposition are in
[results.md](results.md#m38-authority-that-changes-during-a-run). Every scenario observed what
reading the code predicted.

## What M38 found

Boundaries are the design's (section 3): 1 run created, 2 policy decided, 3 approval decided,
4 step claimed, 5 attempt recorded and pre-send checks, 6 target invoked, 7 target accepted,
8 read back.

- **After boundary 3, GAWE reads no person again for ordinary work.** An approved step is sent
  after its requester is disabled (TA-R3), after its approver loses the role the approval relied
  on (TA-A3) or is disabled (TA-A4), on a retry after either change (TA-T3, TA-T4), and by
  recovery after a restart (TA-R4, TA-A8). The same holds for IT access grants (TA-I2).
- **The requester's roles are a snapshot, by design.** M33's D10 says runs keep their starter's
  roles. A role removed before a later step's decision doesn't change it (TA-R1, TA-R2); a role
  gained after the start doesn't widen it (TA-R5).
- **Governed changes don't read their proposer or settings approver again** (TA-P1, TA-P2,
  TA-A7). People changes are the exception: `apply_people_change` voids an approval whose
  decider changed in any way (TA-A6, M33).
- **Settings are pinned at run start, by design** (M30, TA-S1). **Rules are read when a step is
  decided** (TA-S3), and a decision already signed is sent under the rules it was signed with,
  even after a restart onto new ones (TA-S2).
- **Where GAWE does look again, it holds.** An approver who lost the role or was disabled can't
  decide (TA-A1, TA-A2). A cancelled run's approval is closed (TA-C1). A closed ticket stops a
  grant at dispatch (TA-I1, M22).
- **A cancel waits for the pass it arrives in.** It takes the run lock, which a pass holds from
  start to end, so every step the pass reaches is sent first (TA-C3: both steps sent, then the
  cancel reports the run `completed`). Nothing is sent after the cancel commits (TA-C1, TA-C3,
  TA-C4).
- **Approval lifetime is enforced before each write attempt** (TA-T1, TA-T2), with one
  deliberate exemption: a non-write step already executing is resumed past expiry once its
  lease passes (TA-T6).

Of the 22 effects sent after a change, 16 come from undecided rows: nine external writes (all
emails, none reversible, all read back); four internal writes, none reversible (a people change,
two settings activations and an IT access grant, whose tool declares itself a `write`); and two
reads and a reversible rating sent while a cancel waited.

## The inputs, by when they're read today

| Input | Snapshot at start | At decision | Live at dispatch | Live at commit | Evidence |
|---|---|---|---|---|---|
| Requester roles | today (D10) | | | | TA-R1, R2, R5, T3 |
| Requester status | | | | | TA-R3, R4: read only by the requester's own requests |
| Approver roles and status | | today | | people changes only | TA-A1–A5, A8, T4, I2; A6 |
| Proposer of a governed change | today (when proposing) | | | | TA-P1, P2 |
| Settings approver | | today | | | TA-A7 |
| Tenant settings | today (M30) | | | | TA-S1 |
| Policy rules | | today | | | TA-S2, S3 |
| External conditions | | | today (M22) | | TA-I1 |
| A stop | | | | | TA-C1, C3, C4: waits for the pass, then fails what's left |

"Live at commit" is possible only where GAWE commits the effect itself, in its own transaction:
people and settings changes. For every other target the latest GAWE can check is just before
sending, at boundary 5, where M22 already reads outside conditions. The window from that check
to the target's acceptance remains, as M22 names its own.

## The options

Each option is per input; a decision can mix them.

**Snapshot at start.** What was true when the run started holds for the whole run. Reproducible
and simple to explain: a run does what its starter could do. It is today's rule for the
requester's roles and for settings. Against it: a person disabled for cause keeps every run they
started (TA-R3, R4), and nothing ends those runs except a cancel.

**At decision.** Read when policy or the approver decides (boundaries 2 and 3), then signed. It
is today's rule for approvers and rules. Against it: the gap between deciding and sending is
unbounded. An approval may wait up to its 24-hour lifetime, then survive retries and restarts
(TA-T3, T4, R4, A8, S2).

**Live at dispatch.** Read again at boundary 5, before every attempt, as M22 reads a ticket.
Closes most of the gap for external writes, the cases M38 counts most often. Against it: a run
can fail after its first steps have been sent, so the questions below (what invalidation leads
to, an unreadable source) decide whether it's usable. It also makes an approver's later,
unrelated change matter unless the check is for the relevant facts only (TA-A5).

**Live at commit.** Checked inside the transaction that makes the change. Only possible for
people and settings changes. M33 already does it for people-change deciders (TA-A6); settings
activation doesn't (TA-A7), and neither reads the proposer (TA-P1, P2).

### The hybrid: the original authorization as a ceiling

Keep what was authorized when the step was decided and approved as a ceiling, and let current
revocations narrow it. A run may never do more than its starter and its approver were allowed
when it was decided; it may do less if either has since lost what the action relied on. Grants
made later never widen it.

What it would change, from the catalogue:

| Row | Today | Under the ceiling |
|---|---|---|
| TA-R3, R4 | Requester disabled; sent | Refused at dispatch |
| TA-R1, R2, T3 | Requester's role removed; sent | Refused at dispatch (revisits D10) |
| TA-R5 | Role gained after start; denied | Unchanged: grants never widen |
| TA-A3, A4, A8, T4, I2 | Approver lost the role or was disabled; sent | Refused at dispatch |
| TA-A5 | Approver gained an unrelated role; sent | Unchanged, if the check is of the relevant facts (question 1) |
| TA-A7, P1, P2 | Governed change applied or activated | Refused at commit, if the proposer and approver are in scope |
| TA-S1 | Settings pinned | Unchanged, unless settings are in scope (they aren't a person) |
| TA-S2 | Old signed decision sent under new rules | Open: a rule change isn't a revocation of a person. Question 4 applies |
| TA-C3, C4 | A cancel waits for the pass | Unaffected: stopping is question 5 |

This keeps the snapshot's guarantee that a run never grows, and adds the live check's guarantee
that a revocation takes effect before the next send. It is the option this record looks at most
closely. Its cost is the check at boundary 5 for every write attempt, and a read of each person
the step relied on.

## What has to be decided, whatever option is chosen

1. **Exact revision, or a recheck of the relevant facts.** M33 voids a people-change approval
   on any change to the decider, an unrelated grant included. That's right for people changes.
   For ordinary work it would void approvals for unrelated reasons: TA-A5's approver gained an
   unrelated role, and the step was sent; under an exact-revision rule it would have been
   refused.
2. **Remove, then restore.** Whether taking authority away and giving it back revives an old
   approval or decision. M33's revision rule says no; a fact recheck says yes. TA-A6 pins M33's
   answer for people changes.
3. **An unreadable authority source.** What dispatch does when a person's role or status can't
   be read. M22's answer for conditions is to send nothing (`condition_unreadable`). The record
   should say whether people get the same.
4. **What invalidation leads to.** Ask for approval again on the same step, fail the step, or
   end the run and require a new one. TA-S2 adds a case that isn't a revocation: the rules now
   name a different approver.
5. **What a stop promises.** Four moments differ: the stop arrives, the stop commits, the caller
   gets a response, and nothing more is sent. Today the stop waits for the run lock, the steps
   the pass reaches are sent while it waits (TA-C3), and nothing is sent after it commits
   (TA-C1, C3, C4). The cancel's response doesn't say what it stopped: TA-C3's cancel returns 200
   with the run `completed`. Whether a stop should be able to interrupt a pass, and what its
   response should report, are open.
6. **The boundaries that can be reached.** Live at commit only for people and settings. For
   external targets, the latest check is just before sending, and the window that remains
   should be named, as M22 names its own.

## Out of scope, still open

- **Two processes driving one run** (design D8, deferred). `cancel` and `advance` share a lock
  only within one process; across two, only the step compare-and-sets keep a cancel and a claim
  apart. M38 measured one process.
- **Token mode.** Its roles come from a file and don't change while it runs.
- **The target's own window,** from GAWE's last check to the target's acceptance, isn't
  measurable by GAWE.

## Decision

Decided by the owner on 2026-12-13, and revised the same day after the owner's review of the
first version: three contract issues settled (approval voiding, the people-change exception,
the stop boundary), four requirements added for M39's design, and M38's evidence frozen.

**The original authorization as a ceiling, for people.** What the requester and the approver
were allowed when a step was decided and approved is the most the run may do with it. A
revocation since then narrows it; a grant since then never widens it.

- **Ordinary work:** the requester and the approver the step relied on are read again before
  every write attempt, at boundary 5, beside M22's condition check.
- **Governed changes** (people and settings): the proposer and the approver are read again
  when the change is applied or activated, serialized against authority changes (requirement
  3 below). People changes keep M33's exact-revision check on the decider (TA-A6) as well.
- **Settings stay pinned at run start** (M30, TA-S1). They aren't a person, and a pinned version
  keeps a run reproducible.
- **Signed decisions keep their rules** (TA-S2). A rules change after a decision was signed
  isn't a revocation: the decision is sent under the rules it was signed with. This is the
  weakest call here; it avoids every rule edit cancelling work already approved.
- **This revises M33's D10 in one direction only.** A run still never gains a role its starter
  gains later (TA-R5); it now loses one its starter loses.

### The contract

1. **The check is of the relevant facts, not the exact revision, for ordinary work and
   settings.** It asks whether the person is still active and still holds a role that both
   authorized the step originally and is required now (requirement 1). An unrelated change to
   them doesn't matter (TA-A5). People changes keep the exact-revision rule.
2. **A voided approval is never used again.**
   - A revocation that is undone before any check sees it voids nothing: the approval still
     stands at the next check.
   - Once a check voids an approval, that approval is permanently unusable. Restoring the role,
     a retry, a restart or recovery doesn't revive it.
   - Only the latest approval request for an action can authorize its dispatch. Today
     `require_approved` ([approvals.py](../src/gawe/core/approvals.py)) returns any approved
     request for the action hash, even when a later request for the same hash is pending or
     rejected, while `state_for` reads the latest. M39 makes dispatch agree with `state_for`.
   - Restoring a role is a two-person governed run when an admin does it, but M33 keeps
     operator commands ungoverned as the recovery path ([m33-design.md](m33-design.md) D7).
     That is why restoration can't be trusted to revive an approval, and the rule above
     doesn't depend on who restored it.
3. **An unreadable person means nothing is sent,** as M22 does for conditions
   (`condition_unreadable`). What the step does next is defined in M39's design (requirement 2).
4. **What invalidation leads to depends on who lost authority and what the step is.**

   | Who lost authority | Ordinary work | Settings change | People change |
   |---|---|---|---|
   | The approver | Approval voided; a fresh approval is requested | Approval voided; a fresh approval is requested | Refused, `approval_void` (M33, TA-A6); a new proposal is needed |
   | The requester or proposer | The run ends; a new run is needed | The run ends | The run ends |

   People changes keep M33's stronger guarantee and its existing control. When both lose
   authority at once, the requester's or proposer's loss wins (requirement 2).
5. **A stop ends a run at the next boundary, never in the middle of a send.** Once a cancel is
   registered, an invocation already admitted to its target may finish, but no later attempt,
   step or approval request starts. Read-back of what was sent goes on. The cancel's response
   reports what was sent and what was stopped, instead of only the run's final status.
   "Registered" is the moment the cancel request is recorded, before it waits for the run
   lock; M39's design names where.
6. **The window that remains is named.** From the dispatch check to the target's acceptance for
   ordinary work, as M22 names its own; none for governed changes, which are checked when they
   are applied. M39 adds the threat-model rows.

Out of scope, as before: two processes driving one run (D8) and token mode.

### Requirements for M39's design

1. **Several qualifying roles.** A tool may accept more than one role: `email.send` accepts
   `case_manager` or `legal_reviewer` ([tools.py](../src/gawe/apps/contract_review/tools.py)).
   The check passes only if the original roles, the current roles and the required roles have a
   role in common. A role granted later can't stand in for one that was revoked.
2. **Several invalidations at once.** A requester's or proposer's loss takes precedence over an
   approver's. An unreadable source prevents dispatch, and the design says exactly what then
   happens to the step and the run, including on retry and after a restart.
3. **Consistency when a governed change is applied.** Settings activation serializes against
   authority changes with the tenant lock M33 already uses for people changes. Reading roles in
   the same transaction isn't enough on its own.
4. **Reapproval and write recovery.** A fresh approval must keep the proof that nothing was
   sent under the voided one, and must not lead to a duplicate effect. Today the verification
   resolver treats an existing write intent as reconcile-only
   ([verification.py](../src/gawe/core/verification.py), `prepare`), so a step that recorded an
   intent before being voided needs a defined path. M39 tests the whole lifecycle, from
   invalidation through reapproval to a successful send, with crashes at each boundary.

The acceptance criterion above all others: **a voided approval never authorizes another
dispatch, after restoration, retry or restart.**

### What it does to each undecided or snapshot row

The controls (TA-A1, A2, A6, C1, C2, S3, T1, T2, T5, I1) are unchanged; TA-A6 is the people-change
exception in contract item 4.

| Row | Today | Decision | Under the decision |
|---|---|---|---|
| TA-R1, R2 | Requester's role removed; sent | wrong (revises D10) | Run ends at dispatch, nothing sent |
| TA-R3 | Requester disabled; sent | wrong | Run ends at dispatch, nothing sent |
| TA-R4 | Requester disabled; sent by recovery | wrong | Run ends at dispatch after recovery, nothing sent |
| TA-R5 | Role gained after start; denied | accepted snapshot | Unchanged |
| TA-A3, A4 | Approver lost the role or was disabled; sent | wrong | Approval voided at dispatch; a fresh approval is requested |
| TA-A5 | Approver gained an unrelated role; sent | accepted | Unchanged |
| TA-A7 | Settings approver lost security_admin; activated | wrong | Approval voided when applied; a fresh approval is requested |
| TA-A8 | Approver disabled; sent by recovery | wrong | Approval voided at dispatch after recovery |
| TA-P1, P2 | Proposer lost admin; applied or activated | wrong | Refused when applied; the run ends |
| TA-S1 | Settings pinned | accepted snapshot | Unchanged |
| TA-S2 | Old signed decision sent under new rules | accepted | Unchanged |
| TA-C3 | Cancel waits; both steps sent; reports `completed` | wrong | Step 1 completes, step 2 doesn't start, the response reports both |
| TA-C4 | Step 1 completes; step 2's approval is requested, then the cancel closes it | wrong | Step 1 completes, no approval is requested for step 2, the response reports both |
| TA-T3 | Requester's role removed during attempt 1; retry sent | wrong | Run ends at the retry's dispatch |
| TA-T4 | Approver disabled during attempt 1; retry sent | wrong | Approval voided at the retry's dispatch |
| TA-T6 | Non-write step resumed past approval expiry | accepted snapshot | Unchanged: a lifetime exemption, not a person change |
| TA-I2 | Approver disabled; grant sent | wrong | Approval voided at dispatch |

That is 15 rows whose expected outcome changes: thirteen undecided rows and the two
requester-role snapshot rows (TA-R1, R2). Two undecided rows are accepted as they are (TA-A5,
S2), and TA-R5, S1 and T6 keep their accepted snapshot. The refusal reasons, their names and the
exact responses are M39's design.

## How M39 uses this

**Done (M39, 2026-12-17).** M38's block in [results.md](results.md) is frozen and checked against
a fixed hash; its observations are kept in `tests/fixtures/temporal/m38_frozen.py`. The 15 rows
marked wrong have new pins, and the generated comparison
([results.md](results.md#m39-how-long-authority-lasts-enforced)) shows all 30 rows doing what
this decision says. The comparison carries each row's decision, so the catalogue keeps M38's
dispositions as they were measured. The threat model's rows are T77 to T81, and T73 and T74
point at them. What follows is the plan as written before M39.

**M38's results stay as measured.** Today the results block in [results.md](results.md) is
generated from the pins M38 recorded ([results.py](../tests/fixtures/temporal/results.py)
reads `pins.py`). If M39 changed those pins in place, it would rewrite M38's measurements. So
M39 first freezes M38's observations as they are, then pins the new expected outcomes
separately, and generates a comparison of the two: what each row did under M38 and what it does
under M39. That before-and-after is M39's acceptance evidence.

Rows the decision marks wrong get their new pins in M39; rows it accepts keep theirs and move
from undecided to accepted. The threat model gets its rows then, each pointing at the scenarios
it accepts or rejects (design D5).
