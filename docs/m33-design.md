# M33 design: Governed changes to people and roles

Status: **Done 2026-12-07, merged to `main`.** Built as designed through rev 5, in [m33-plan.md](m33-plan.md) S1–S6, plus migration 0018 (GAWE's own approval closures, a bug from before M33 found in S3). D1–D10 as recommended; questions 3 and 4 answered. Base: `main` with M37 and its demo fix. No
paid runs were needed. Section 7 lists the questions; D1–D10 each give a recommended option.

**Rev 2** folds in the owner's review of rev 1, which tightened D4–D7:
- the lockout guard is checked under one tenant-wide lock, and keeps a governing pair: an active
  `admin` and a different active `security_admin` (D4);
- a new invite creates nobody until it's approved and applied; "no such person" is a base of its
  own, and two invites for one email can't both be open (D5);
- proposals bind a per-person authorization revision that only moves forward, so disable then
  enable, or remove then restore, still makes an old proposal stale (D5);
- the database function checks the approval row itself, bound to the run, step and action hash,
  with its expiry; whether a change needs approval follows from what it does, and any addition
  does (D6, D7).

**Rev 3** folds in the owner's second review:
- the approver's own authorization revision is recorded when they decide, and must be unchanged
  when the change applies, so disable then enable, or remove then restore, can't revive a voided
  approval (D6);
- every way a proposal ends is spelled out, including expiry, cancellation, refusal and orphans,
  and recovery after a crash recognizes a change already applied without applying or checking it
  again (D6, D7);
- the two-person limit is corrected: two people form a governing pair and can invite a third
  (section 6, question 2).

**Rev 4** corrects rev 3's recovery and cleanup text against the code, and records the owner's
answers to questions 3 and 4 (an approval expires if not applied in time; the approver's
revision is compared whole):
- recovery never calls the function again: once a write's verification job exists, a rerun goes
  to `Executor.reconcile`, which only reads back. The read-back confirms the applied change's
  record, not the person's current roles, which may have changed legitimately since (D6);
- M30 settles orphans only at startup (`recover_interrupted`), and an expired approval fails its
  step only when something drives the run. A new maintenance job kind settles people proposals
  on the sweep, normally on the next tick, with overdue monitoring for delays (D7).

**Rev 5** (owner's wording note): cleanup is described as normally on the next sweep, with the
overdue count covering backlog, contention and a stopped sweep, not as a hard bound (D7).

## 1. Purpose and boundaries

Since M32, real people sign in through OIDC, but who they are in GAWE (invited, active,
disabled) and what they may do (their roles) change only through operator commands:
`python -m gawe.admin invite`, `roles`, `disable`, `enable`. Those run on the server with the
database owner's login. A company in a pilot can't add a reviewer, take a role away or lock out
someone who left without asking whoever runs the servers. And the operator commands leave no
record in GAWE: no audit event, no second person.

M33 lets a company change its own people through GAWE, governed the way M30 governs settings:
- an admin proposes a change: invite someone, grant or remove roles, disable or enable someone;
- GAWE checks it and shows what it changes;
- a second person approves where the change grants anything (D2);
- it applies only if the person is still as the proposal saw them;
- every change, applied or not, is kept.

The agent can never propose, approve or apply a change.

**In scope:** people in OIDC mode (Postgres): invites, roles, disable and enable. A People page.

**Out of scope:**
- scripts (`add-service`): registering one ties GAWE to a client in the provider, which is the
  "providers in the database" option M32 put off;
- linking by subject (`link`): an operator's tool for providers whose emails can't be trusted;
- token mode and the demo (D9): their people come from a file;
- roles from the provider's groups (`RoleResolver` was left open for it; a later milestone);
- removing people. Nothing deletes a user today, and runs and audit events refer to them.

## 2. What exists

- **People and roles (M32, migration 0014).** `users` has a `kind` (person or service) and a
  `status` (invited, active, disabled). Roles are rows in `roles`, per tenant, attached through
  `user_roles`, which carries its tenant so a role can't cross tenants. Role names are free
  text: the operator command accepts any lowercase name.
- **Roles are read on every request.** `DatabaseRoleResolver` reads a person's roles each time
  their session is checked, so a change takes effect on their next request. A run keeps the
  roles its starter had when it began (`runs.roles`), and policy uses those.
- **The database limits the API.** The application role `gawe_app` may link identities, run
  sign-ins and sessions, set display names, and move a person from invited to active. A trigger
  refuses every other status change from it, and it has no grant on `roles` or `user_roles`.
  Everything else is the operator's. M33 has to open some of this, and that's the main risk.
- **Disable** sets the status and revokes the person's sessions in one transaction; their open
  event streams end within 6 seconds (M32).
- **A governed run (M30).** A settings change is a run with the `settings` profile, whose plan
  the server writes: one step, the trusted-only `gawe.settings.apply`. The engine's own rule
  (`core/policy/builtin.yaml`) sends it to a `security_admin`, and startup refuses any app rule
  that could loosen it. Approvals already refuse the requester (separation of duties), bind the
  action hash and expire after 24 hours. Applying is conditional on the base version. Proposals
  are never edited; they end applied, superseded or rejected.
- **Roles the code relies on:** `admin` (propose settings), `security_admin` (approve them, and
  read settings), `case_manager` (request an undo), and the approver roles the apps' rules name
  (`legal_reviewer`, `finance_approver`, `security_admin`).
- **People lookups (M36):** `GET /v1/people?id=` gives names and emails for display, for any
  person in the tenant, not scripts.

## 3. Decisions for the owner

### D1. How a change is applied

| Option | Assessment |
|---|---|
| **A. A governed run, like M30 (recommended)** | A proposal starts a run with a `people` profile; the server writes one step, the trusted-only `gawe.people.apply`, and the engine's rule decides who approves. The approval, the audit chain, expiry, the inbox and the step trace all work as they do for settings and every other action |
| B. A separate approval queue for people | Less machinery per change, but a second approval system with its own rules and audit, outside everything the threat model already covers |

A proposal names one person and one kind of change: `invite` (an email, optional name and
roles), `roles` (roles to add, roles to remove), `disable` or `enable`. One person per proposal
keeps the approval card exact and the conflict check simple; inviting a team is several
proposals.

### D2. What needs a second person

| Option | Assessment |
|---|---|
| **A. Anything that grants needs approval; taking away is immediate (recommended)** | Granting a role, inviting someone (an invited person who signs in can read every run in the tenant, T60) and enabling someone need a `security_admin`'s approval. Removing a role and disabling someone take effect as soon as an admin asks, recorded the same way. Offboarding shouldn't wait for an approver, and a removal can't raise anyone's access |
| B. Everything needs approval | Uniform, but disabling someone who just left, or who is misusing access, waits up to a day for a second person |
| C. Nothing does; admins change people directly | Simple, but one admin can make themselves or a friend `security_admin` and approve their own settings changes through them |

Whether a change needs approval follows from what it does, not from a flag the proposer sets:
it needs one if it adds anything (an invite, any role added, enabling someone), even when the
same change also removes roles. Only a change that does nothing but remove roles or disable
someone applies at once (D6 checks this again in the database).

Option A's cost: an admin acting alone can still disable people and remove roles. D4 stops them
leaving the tenant without a governing pair; down to that, a rogue admin can disrupt, and can't
gain anything.

### D3. Who proposes and who approves

- **Propose:** `admin`, as for settings.
- **Approve:** `security_admin`, through a new engine rule beside the settings one
  (`gawe-people-change-needs-security`), which no app can loosen.
- **Never the subject.** The proposer can't propose a change to themselves, and the approver
  can't approve a change to themselves. Without this, an admin who is also a `security_admin`
  could get a colleague to propose them a role and then approve it. This is new: today's
  approvals only refuse the requester. It is checked when the approval is decided and again
  when the change applies.
- **Granting `admin` or `security_admin`** follows the same rule. Two people who agree can still
  give each other anything, as with settings (M30 accepted the same limit, section 6).

### D4. Guards on every change

**A governing pair.** Governed changes need two different people: an active `admin` to propose
and a different active `security_admin` to approve. One person holding both roles can't approve
their own proposals, so "at least one of each" isn't enough. The rule: after any change, the
tenant must still have a governing pair, an active `admin` and an active `security_admin` who
are different people. A change that would break it is refused with `no_governing_pair`. A tenant
that has no pair (one person holding both roles, say) can't make governed changes through the
API at all; the People page says so, and the operator commands are the way out.

**Checked under one lock per tenant.** Locking only the person changed isn't enough: two admins
disabling two different `security_admin`s at once would each see the other one still there. So
every change, from the API or an operator command, takes a lock on the tenant's row first
(`SELECT … FROM tenants … FOR UPDATE`), then the person's row, then checks the pair and applies.
Changes in one tenant are serialized; other tenants aren't touched. People changes are rare, so
the cost is a short wait, not a bottleneck. The proposal-time check is advisory; the one that
counts is inside the apply transaction.

**The other guards**, checked when proposed and again inside the apply transaction:
- **Known roles only.** A role can be granted only if something uses it: the engine's own roles
  (`admin`, `security_admin`, `case_manager`) and every approver role in the loaded apps'
  rules, worked out at startup. A typo can't create a role nobody checks. Roles already in the
  database that aren't known are shown, and can be removed, not granted.
- **People only.** Scripts aren't changed through the API.
- **The same tenant.** As every lookup: another tenant's user is indistinguishable from an
  unknown one.
- **Invites:** the email is checked as the operator command checks it. D5 covers new and repeat
  invites.

**Operator commands** check the pair too and refuse to break it unless given
`--allow-no-governing-pair`, for recovery and first setup (a tenant's first admin has no pair yet).

### D5. What a proposal is bound to

The person can change between the proposal and its approval: another change applies, an
operator runs a command, they sign in for the first time.

| Option | Assessment |
|---|---|
| **A. A per-person authorization revision (recommended)** | `users.auth_revision`, a number that only goes up. Every change to a person's status or roles moves it: API changes, operator commands and the first sign-in (invited to active), by trigger, so no path can skip it. The proposal records the revision it saw and the action hash covers it; applying refuses with `person_changed` if it moved, and the proposal ends `superseded`. Same protection as M30's base version |
| B. A hash of the status and roles | Rev 1's choice. Disable then enable, or remove a role and restore it, gives the same hash, so an old proposal would become valid again |

**A new invite has no person yet.** Rev 1 assumed a subject row; a new invite has none, and
creating an `invited` user while the approval waits would let them sign in under today's code
before anyone approved. So:
- a proposal to invite an email nobody in the tenant has records the base **absent**: no user,
  no revision;
- nothing is created until the approved change applies. Applying creates the user as `invited`
  with the change's roles, in one transaction, after checking the email is still absent
  (ignoring case). If someone with that email appeared meanwhile (an operator invite, another
  change), it refuses with `person_changed` and the proposal ends `superseded`;
- **one open invite per email per tenant:** a unique index on open invite proposals by
  lower-cased email refuses a second (`invite_pending`) until the first ends;
- **re-inviting** a person who exists but isn't linked (`invited` with no link) is a change to
  that person, bound to their revision as any other. A linked or disabled person can't be
  invited; disabled people are enabled instead.

### D6. How the database lets the API change people

Today the database refuses these changes from the API. Opening them is the point of M33 and its
main risk: a bug in any API path, or SQL injection anywhere, could grant roles.

| Option | Assessment |
|---|---|
| **A. One function the API may call, and nothing else (recommended)** | No new grant on `user_roles`, `roles` or `users.status`. Instead `apply_people_change(change_id)`, a `SECURITY DEFINER` function, applies one recorded change under the checks below and marks it applied in the same transaction |
| B. Grant the API `INSERT`/`DELETE` on `user_roles` and wider status changes | Simplest. Then the database no longer backs anything: any code path with the API's login can grant any role |
| C. Keep the database closed; an operator job applies approved changes | No new database right, but every approved change waits for an operator, which is what M33 is meant to end |

**What the function checks, all in one transaction**, after taking the tenant lock and the
person's row lock (D4):
1. The change row is `proposed`, in this tenant, and of a known kind. Any other state refuses;
   an `applied` one with `already_applied` (recovery never calls the function again, below).
2. **Whether it needs approval, from its content:** it does if it adds anything (an invite, a
   role added, enabling someone). A change that needs none must only remove roles or disable.
3. **If it needs approval, the approval itself:** the change names its run, step and action
   hash when it's proposed, and the function reads the `approvals` row for that step:
   - decision `approved`, for the same step and the same action hash as the change;
   - `approver_role` is `security_admin`;
   - decided before its `expires_at`, and applied no later than that `expires_at` either: an
     approval that wasn't used within its lifetime (24 hours from the request) can't be used,
     and the change is proposed again;
   - the decider is neither the proposer nor the subject;
   - **the decider is as they were when they decided.** A trigger on `approvals` records the
     decider's `auth_revision` in the row at the moment the decision is written
     (`decider_revision`; the API can't set it). Applying requires their revision now to equal
     it, and them to be active and hold `security_admin`. Any change to the decider since,
     including disable then enable or a role removed and restored, voids the approval
     (`approval_void`). So does an unrelated change to their roles, such as a new role granted
     in between: strict, and the change is proposed again;
   - each approval applies at most one change (a unique reference from the change row).
4. **The base:** the person's `auth_revision` equals the change's, or, for a new invite, nobody
   in the tenant has the email.
5. **The guards** (D4): known roles, people only, a governing pair afterwards.

Only then does it change the person, move their revision and mark the change `applied`, all in
one transaction. Any failed check raises a fixed code and changes nothing; the engine then
settles the change in its own transaction (D7).

**Recovery after a crash.** The write path already handles this, and M33 relies on it rather
than on the function. Before dispatch, the executor records a verification job for the step.
If the process dies after the function's transaction commits but before the step is recorded
as succeeded, the step is resumed on restart, and because its verification job exists, the
executor calls `reconcile`: it reads back, never enters write code again, and doesn't check the
approval (which may have expired by then). So the function is never called twice for one
step, and an expired approval or moved revisions can't turn a committed change into a failure.

**The read-back** confirms the change, not the person: it reads the `people_changes` row by the
step's change id and checks it is `applied`, by this run, step and approval, with the values the
approval covered. It doesn't compare the person's current roles or status: another change, an
operator command or a first sign-in may have moved them since, legitimately, and that mustn't
make this step look failed or unknown. A change that isn't `applied` reads back as not done;
one applied by another step or approval is a disagreement.

As a backstop, the function refuses a change that is already `applied` (`already_applied`),
whatever step calls it, so a bug that skipped the verification job still can't apply twice.

The database still can't check that a real person decided (the API writes the approval too), but
a role now moves only if two rows written on different paths agree on the run, the step and the
action hash, name three different people, and the decider is unchanged since deciding. That's the same
kind of backing M32 gave sign-in.

### D7. What's kept

- **`people_changes` (migration 0017):** one row per change: tenant, subject (null for a new
  invite, filled in when applied), email for invites, kind, the values (name, roles added and
  removed), the base revision (null for a new invite), who proposed, the run, step and action
  hash, the approval applied (if any), the state and when.
- **States:** `proposed` → one of:
  - `applied`: only `apply_people_change` sets it;
  - `rejected`: the approver rejected it;
  - `expired`: the approval expired undecided, or was approved but not applied before its
    `expires_at`;
  - `cancelled`: the run was cancelled, or the proposal never got a run (an orphan, below);
  - `superseded`: the base moved (`person_changed`, or the invited email now exists);
  - `refused`: another apply check failed, with its code (`no_governing_pair`,
    `approval_void`, `unknown_role`, and so on).

  There is no `approved` state: approval lives in the `approvals` row, and the function reads it
  there, so the two can't disagree. A trigger allows only moves out of `proposed`, never back,
  never a change to the values, and lets the API set every end state except `applied`.
- **Settling when the run ends.** The engine settles the change from how the run ended, as M30
  settles settings proposals through `finished`: the step succeeded (`applied`, already set by
  the function), the approval was rejected or expired, the run was cancelled, or the step failed
  with an apply code (`superseded` or `refused`, with the code). A failed apply never leaves a
  change `proposed`.
- **Settling what nothing drives.** Two cases need a clock, not a run:
  - an approval that expires undecided fails its step only when something drives the run
    (`approval_expired`); nothing does while it waits;
  - a proposal whose run never started (the process died between the two writes). M30 handles
    this only at startup (`recover_interrupted`), which is too rare for an index that blocks
    invites.

  So M33 adds a maintenance job kind, `people_changes`, run by the existing sweep
  (`python -m gawe.maintenance sweep`, every 30 seconds by default,
  `GAWE_MAINTENANCE_INTERVAL_SECONDS`). Each tick it: drives every people run whose approval has
  expired, so its step fails and `finished` settles it `expired`; cancels proposals older than
  five minutes that have no run (an orphan); and settles any `proposed` change whose run has
  already ended, in case `finished` was missed. It reports a heartbeat like every kind, and an
  overdue count (open changes past their approval's expiry by more than two intervals) so a
  stopped sweep is visible. Startup recovery does the same once, as M30's does.
- **How long an invite stays blocked.** The one-open-invite index (D5) is held until the change
  settles: normally the approval's lifetime (24 hours), or five minutes for an orphan, and then
  the next sweep. That isn't a hard bound: the runner pages through due jobs, so a backlog or a
  contended claim can push it a tick or more later, and a stopped sweep leaves the change
  `proposed` until it runs again or the API restarts. The overdue count and the heartbeat alarm
  are what cover those delays.
- **Immediate removals** are recorded `proposed` and applied in the same request, through the
  same function, so the record and the checks are the same.
- **Operator commands** record their changes here as applied by `operator`, with no run, and
  move the revision like any other change. The commands themselves stay ungoverned: they're the
  recovery path, and the database owner is trusted (threat model, Assumptions).
- **The run's audit chain** covers changes that needed approval, as for settings.

### D8. API and UI

- `GET /v1/people/members`: the tenant's people with status and roles, for `admin` and
  `security_admin`. (The existing `GET /v1/people?id=` stays the display lookup.)
- `POST /v1/people/changes`: an admin proposes. Returns the change with its preview: roles
  before and after, and for a grant or invite, which approvals and actions the person could then
  decide (by the rules that name those roles) and that they would read every run in the tenant.
  `202` for an immediate removal, applied; `201` with the run for one waiting for approval.
- `GET /v1/people/changes?subject=&state=`: the history.
- Approval goes through the existing inbox. A people change has its own approval card, as
  settings have: the person, before and after, and the proposer, with the email or user id
  beside every name (M36).
- **UI:** a People page (list, propose, history) for `admin` and `security_admin`, and the card.

### D9. Token mode and the demo

| Option | Assessment |
|---|---|
| **A. OIDC mode only (recommended)** | In token mode people and roles come from a file read at startup; changing them through the API would mean a second, file-backed implementation for development only. The People page says changes need OIDC mode |
| B. Both, with a memory store | A demo scene becomes possible (Dana invites a reviewer, Sam approves), but the token file's roles would no longer be the truth, and the demo's one-click sign-in assumes they are |

If the demo is wanted, a later step could add it with the memory store as its own decision.

### D10. What happens to work already in flight

Roles are read on every request, so a change applies to the next request: someone who loses
`legal_reviewer` can no longer decide an open legal approval, and it waits for another. Runs
already started keep their starter's roles (`runs.roles`), as now; M33 doesn't re-check running
runs. Disable already ends sessions and streams. This is stated, not changed.

## 4. What changes, if approved

- **Engine:** a `people` profile and the trusted-only `gawe.people.apply` tool, written by the
  server like settings; the engine rule `gawe-people-change-needs-security`; a "never the
  subject" check on deciding and on applying.
- **Maintenance:** the `people_changes` job kind and its heartbeat (D7); the people step's
  read-back against the change record (D6).
- **Identity:** the known-roles list at startup; the guards and the governing pair (D4);
  `people_changes` and its store; operator commands taking the tenant lock, checking the pair and
  recording their changes.
- **Postgres, migration 0017:** `users.auth_revision` and the triggers that move it (status and
  `user_roles` changes, first sign-in included); `approvals.decider_revision`, set by trigger
  when a decision is written; `people_changes` with its state trigger and the
  one-open-invite-per-email index; `apply_people_change` as `SECURITY DEFINER`; `EXECUTE` on it
  for `gawe_app`, and no other new grant.
- **API and UI:** D8.
- **Tests:**
  - each guard; the subject check on decide and apply;
  - the governing pair: two admins each disabling a different `security_admin` at once (one is
    refused), a person holding both roles not counting as a pair, operator commands refusing
    without the flag;
  - staleness: disable then enable, and remove then restore, each superseding an old proposal;
    a first sign-in superseding one;
  - invites: no user exists while the approval waits (so nobody can sign in); a second invite
    for the same email refused; an operator invite meanwhile superseding the proposal;
  - the function, in SQL: refusing a missing, rejected, expired or reused approval, one for
    another step or action hash, a decider who is the proposer or subject, a decider whose
    revision moved since deciding (disabled then enabled, a role removed then restored, a new
    role), an addition marked immediate, a cross-tenant or stale change; `gawe_app` unable to set
    `decider_revision`, write `user_roles` or change a status directly;
  - settling: rejected, expired undecided, approved but expired before applying, cancelled, each
    apply refusal, and an orphan, each leaving `proposed` with the right state, and a new invite
    for the same email accepted afterwards;
  - recovery: a crash after the function commits and before the step is recorded; on restart
    the step goes to read-back without calling the function, after the approval has expired and
    the person has changed again, and succeeds; the function refuses a second apply
    (`already_applied`); the read-back reports a change applied by another step as a
    disagreement;
  - the sweep job: an expired undecided approval settled `expired` on the next tick, an
    orphan `cancelled`, a missed `finished` settled, the overdue count when the sweep is stopped,
    and a second invite for the same email accepted after each;
  - the inbox and card; a negative matrix (each check removed in turn fails a test).
- **Docs:** oidc.md (people through the API; operator commands for recovery), api.md, the
  threat model (new rows: escalation through a proposal, lockout, a stale change, the database
  function as the backstop; the "Not covered yet" line changes), roadmap.

## 5. Expected changes to existing numbers

None: token mode, the demo and every benchmark group are untouched. Postgres and schema test
counts grow with migration 0017.

## 6. Limits

- Two people who agree can grant each other anything, including `admin` and `security_admin`.
- A rogue admin can disable people and remove roles alone, down to the governing pair.
  Disruption, not escalation; the operator commands recover.
- A tenant without a governing pair (one person holding both roles, say) can't change people
  through the API. Two people, an `admin` and a different `security_admin`, are a pair: they can
  invite a third.
- A change that needs approval needs a proposer and an approver who are both someone other than
  its subject (D3). So with only the pair, neither member can be granted anything through the
  API until there's a third person who can propose or approve in their place. A removal-only
  change to a member needs just an admin who isn't the subject, and still can't break the pair.
- The approver's revision is compared whole: an unrelated role granted to them before the change
  applies voids their approval too.
- People changes in one tenant are serialized by the tenant lock.
- The database checks a change's records and the approval row, not that a real person approved:
  the API writes both.
- Operator commands stay ungoverned. They're now recorded in GAWE, by the database owner, who is
  trusted.
- Roles still change only in GAWE. A provider's groups aren't read (a later milestone).
- A role change doesn't touch runs already started (D10).
- Scripts, links by subject and removing people stay operator commands.

## 7. Questions for the owner

1. D1–D10 as recommended? The ones that matter most: D2 (removals immediate), D4 (a governing
   pair kept under a tenant lock) and D6 (a database function that checks the approval row).
2. Is "never the subject" (D3) right for approvers as well as proposers? It means a change that
   needs approval to either member of the governing pair needs a third person to propose or
   approve it. Removal-only changes don't.
3. ~~Should an approval that wasn't applied within its lifetime be voided?~~ **Answered
   2026-12-07:** yes, it expires before applying (D6).
4. ~~Compare the approver's revision whole, or only their status and `security_admin`?~~
   **Answered 2026-12-07:** whole (D6).
5. Leave the demo out (D9)?
6. Name: M33, as the roadmap has it.
