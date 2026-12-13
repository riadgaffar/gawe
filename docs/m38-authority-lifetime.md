# How long authority lasts in a run: options

Status: **for the owner to decide.** Written at the end of M38 (2026-12-13), as
[m38-design.md](m38-design.md) D7 sets out. It lays out the options and M38's evidence for and
against each; it decides nothing. M39 changes GAWE once this is decided, and the pins of the rows
the decision marks as wrong change with it (design D6): that diff is M39's acceptance test.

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

## How M39 uses this

Once decided, each row this record marks as wrong has its pin changed in
`tests/contract/test_temporal_authority.py` and `tests/fixtures/temporal/pins.py`, and the
threat model gets its rows then, each pointing at the scenarios it accepts or rejects (design
D5). Rows it accepts keep their pins and move from undecided to accepted.
