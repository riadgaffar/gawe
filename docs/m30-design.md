# M30 design: Self-service settings

Status: **Approved 2026-11-27** (D1–D9 as drafted, each with the recommended option). Built and
merged 2026-11-28 (section 8). No paid runs are needed.

## 1. Purpose and boundaries

M29 gave each company its own settings: internal and blocked domains, the ratings that always need
legal, the large-deal line. They come from a file read once at startup, and changing them means
editing the file and restarting. That works for a demo, but it makes the operator the only person
who can change a company's rules, with no record of who asked for the change or who agreed.

M30 lets a company change its own settings through GAWE, governed like any other risky action:
- a person proposes new values;
- GAWE checks them against the app's schema and shows what would have ended differently;
- a second person approves;
- only then does the new version take effect.

Every version is kept, nothing is edited in place, and the agent can never propose, approve or
apply a change.

**In scope:** each app's per-tenant settings, the ones M29 put in `SETTINGS_SCHEMA` (contract
review's four; IT access's and event replay's own).

**Out of scope:**
- the YAML policy rules themselves;
- approver roles (they come from the token file today, and from OIDC later);
- connector credentials (M23 keeps them out of reach on purpose);
- a hosted, multi-company sign-up.

Self-service configuration could also cover approver roles and credentials. This milestone covers
thresholds and domains only. Roles wait for OIDC; credentials stay an operator's job.

## 2. What exists

- **Settings:** `TenantSettings` (M29) holds one app's schema, defaults and per-tenant values,
  checked and frozen. Policy reads them through `$tenant.*` variables, and M27's captured
  variables use the tenant's large-deal line. Each decision reads the settings when it is made.
- **A re-evaluation that works on stored steps:** the next-day review (M16b) re-runs policy on a
  stored step's resolved arguments, with the run's findings and the app's history as of the run's
  start, and reports `inputs_changed` when the outcome differs. A dry run is the same call with
  the draft settings.
- **Trusted runs:** undo (M26) starts a run with a plan the server writes, made of trusted-only
  tools. The public run route refuses that profile, and the run goes through policy, approval,
  execution and read-back like any other.
- **Separation of duties:** an approval can never be decided by the person who requested it.
- **M23's inventory:** no route, tool or maintenance command changes a control, and the tests pin
  every route. Tenant settings are listed as a control. This milestone is the first deliberate
  exception, so the inventory changes with it.
- **Roles:** `admin` (cancels or resumes any run) and `security_admin` (approves access to
  systems that hold other apps' controls) already exist.

## 3. Decisions for the owner

### D1. How a change is applied

| Option | Assessment |
|---|---|
| **A. A settings change is a trusted run (recommended)** | Proposing starts a run with one step, `gawe.settings.apply`, whose arguments are the app, the tenant, the new values, their hash and the version they replace. It goes through policy, a signed decision, approval bound to the action hash, execution, read-back and the run's audit chain, all of which exist. The UI's run, approval and audit pages work for it unchanged |
| B. A separate settings workflow with its own approvals table and audit trail | More obvious to read, but it duplicates approvals, signing, audit and anchoring, and a second approval path is a second thing to get right |

With A, the step's tool is trusted-only and engine-level, not an app tool: no plan the Planner
writes can name it, and the public run route refuses its profile, as with undo.

### D2. Who may propose and approve

| Option | Assessment |
|---|---|
| **A. `admin` proposes, `security_admin` approves, never the same person (recommended)** | Uses the roles that exist. The approval rule is built into the engine, not an app's YAML, so no app's policy file can loosen it |
| B. One new role, `settings_admin`, for both, with two different people | Cleaner name, but one role can then do both halves; separation rests on there being two people |
| C. A per-setting approver (e.g. legal approves `review_levels_always`) | Closest to how a company works, but it is the "approver roles" problem, and it needs a design of its own |

Built-in rule, with A: `gawe.settings.apply` always needs approval by `security_admin`, and
no rule can allow it. The requester can't decide their own request, as today.

### D3. When a new version takes effect

| Option | Assessment |
|---|---|
| **A. A run keeps the version it started with (recommended)** | The run records the settings version at creation. Every decision in it, including after a pause, a restart or a resume, reads that version, and the next-day review re-checks with it, so a later change doesn't read as `inputs_changed`. The dry run lists runs still in progress that will keep the old version, and an admin can cancel them |
| B. Every decision reads the active version | A tightening reaches runs already waiting, but a loosening does too, and one run's steps can be decided under two different versions, which is hard to explain afterwards |
| C. The stricter of the run's version and the active one | Safest on paper. Each decision is evaluated twice, and "stricter" is only well defined per outcome, not per setting |

A needs one new column on runs (migration 0013). Runs from before M30 have no version; they read
the active one, which until a first change is the file's values or the defaults, as today.

### D4. What the dry run shows

The dry run re-evaluates the tenant's decided steps from the last 7 days, capped at 500, under the
current version and under the draft, with each run's findings and history as of its start. It
reports:
- counts by change (for example, 12 steps from `needs_approval` to `allow`);
- for each changed step, its run, step, tool and both outcomes with the rules that fired, and no
  argument values (what responses never contain stays as it is);
- runs in progress that will keep the current version (D3).

It runs when a proposal is made, and the result is saved with the proposal and shown on the
approval card before the decision.

What it can't show: a different plan. A model might have planned differently under other
settings, and steps that never reached policy aren't counted. The card says so.

### D5. Versions and their states

Each tenant and app has numbered versions that are never edited:
- `proposed`: checked against the schema (an invalid proposal is refused and never stored), with
  its dry run;
- `active`: the one new runs get. Exactly one at a time; the file's values (or the defaults) are
  version 1;
- `rejected`: the approver said no, or the request expired;
- `superseded`: another change was applied first, so its base version is no longer active.
  Applying checks the base version in the same transaction, like M16's record revisions, and
  refuses if it has moved;
- `retired`: active before, replaced by a newer version.

Going back means proposing an older version's values again, through the same approval. There is
no separate rollback path.

### D6. The startup file

| Option | Assessment |
|---|---|
| **A. The file seeds version 1 only (recommended)** | At startup, a tenant with no stored versions gets one from the file (or the defaults). After that the store is the source. If the file disagrees with an active version, startup logs which tenants differ and keeps the store's values |
| B. The file always wins | Restarting would silently undo approved changes |
| C. Refuse to start if they differ | Safe, but an old file left in place blocks every restart |

Memory stores have nothing to keep, so the file seeds every start, as today.

### D7. Where versions are stored

A `tenant_settings_versions` table (migration 0013): tenant, app, version, state, values, their
SHA-256, the base version, who proposed and who decided, times, the dry run's summary and the run
that applied it. A trigger allows only the state changes in D5 and never a change to the values,
and the limited `gawe_app` role has no DELETE. Memory stores get the same contract, and the
contract tests run against both.

### D8. The UI

- A **Settings** page for admins: each app's active values per field, the version history (who,
  when, which run), and a form for a new version that shows the schema's choices (for example,
  the rating levels as checkboxes). It shows the checker's errors and starts nothing on invalid
  input.
- The **approval card** for `gawe.settings.apply` shows each field as was and now, the dry run's
  counts and changed steps, and the runs that keep the old version, before Approve and Reject.
- The run and audit pages work unchanged.

### D9. The demo

| Option | Assessment |
|---|---|
| **A. One admin and one security approver per company, and a scene (recommended)** | Add Dana (admin) and Sam (security) to each company. The new scene: Big-Deals' admin turns the every-low rule back on, the dry run shows the fooled C-1003 rating would now wait for legal, and Sam approves. It shows the point of M30 in one minute |
| B. No demo change | Less work. The feature is then visible only with a real setup |

## 4. What changes, if approved

- **Core:** a settings version store (memory and Postgres); `TenantSettings` reads the active
  version, or the run's version under D3; the startup seeding in D6.
- **Engine:** the trusted-only `gawe.settings.apply` tool with its preparer (values hash, base
  version), the applier (compare-and-set on the base version) and read-back (the stored active
  version); the built-in rule in D2; the run's settings version.
- **API:**
  - `GET /v1/settings`: active values, schema and history, for `admin` and `security_admin`;
  - `POST /v1/settings/proposals`: checks the proposal, runs the dry run and starts the run,
    for `admin`;
  - `GET /v1/settings/proposals/{id}`: the proposal and its dry run.

  Approval uses the existing decision route.
- **M23's inventory:** the three routes are added with what they may change. The proposal route
  is the only one that can start a settings run. Tests show that no tool, plan, maintenance
  command or other route can, that a planner-written plan naming the tool is refused, and that
  the public run route refuses the profile.
- **UI:** D8, and D9 if chosen.
- **Tests:**
  - **The lifecycle:** propose, approve, apply, read back; rejection; expiry; supersession by a
    concurrent change.
  - **Refusals:** schema errors; self-approval; a proposal from a non-admin; an approval by
    anyone but `security_admin`.
  - **Versions and the dry run:** a run keeping its version across a pause and a restart; the dry
    run's counts against hand-written expectations; the review not flagging a change made after
    the run started.
  - **Postgres:** the trigger refusing an edit to values.
  - **Negative matrix:** a planner plan naming the tool; an app rule allowing it; the base-version
    check removed; self-approval; a run reading the active version instead of its own.
- **Docs:** API, threat model (T50 rewritten: settings change only through a two-person governed
  run; a new row for the dry run's limits), the demo script, the roadmap row.

## 5. Expected changes to existing numbers

None. Until a first change, every tenant's active version equals what M29 reads today, and runs
without a version read the active one. Every benchmark group should stay identical; any record
that moves is reported first.

## 6. Limits

- The dry run replays decisions, not planning: it can't say what a model would have done under
  other settings.
- Two people, not two organisations: an admin and a security approver who collude can change a
  company's settings. The record shows who did it.
- Settings only. Rules, roles and credentials stay with the operator.
- An approved loosening applies to new runs only, and so does a tightening (D3).
- The approvals are still decided through token sign-in. OIDC is Pilot-ready.

## 7. Approval

Approved by the owner on 2026-11-27: D1–D9 as drafted, each with the recommended option, the name
M30, migration 0013 (a run's settings version and the versions table), the three routes, and no
paid runs. The build plan is in `docs/m30-plan.md`, for a separate approval.

## 8. Build record

Built 2026-11-27 to 2026-11-28 on `self-service-config` in seven steps (S1–S7 in
`docs/m30-plan.md`, which records each step's details), D1–D9 as approved, no paid runs. Committed by the owner
and merged to `main` on 2026-11-28.

- **D1, a governed run:** `gawe.settings.apply`, trusted-only, with a server-written plan; the
  public run route refuses the `settings` profile; approval, signed decision, conditional apply,
  read-back and audit as for any write.
- **D2, who:** `admin` proposes, `security_admin` decides, never the proposer. The engine's own
  rule, `gawe-settings-change-needs-security`, and startup refuses any app rule that could
  allow the tool or send it elsewhere.
- **D3, each run keeps its version:** `runs.settings_version` (migration 0013), named in
  `run.created`, read by every decision and by the next-day review.
- **D4, the dry run:** the last 7 days, at most 500 steps, each re-evaluated under its run's
  version and under the draft; counts by outcome, changed steps and runs in progress, never an
  argument value; saved with the proposal.
- **D5–D7, versions:** `tenant_settings_versions` with a guard trigger. The file seeds version 1;
  activation is compare-and-set on the version replaced; proposals settle as active, superseded
  or rejected; a proposal a crash left without a run is settled at startup.
- **D8, the UI:** a Settings page with a form from the schema, and the settings approval card
  (was/now, the dry run).
- **D9, the demo:** Dana and Sam at each company, and the Big-Deals scene; `bench demo` 26 cases.

At the end:
- `make check` 3816 passed, 109 skipped;
- UI 85 model and 34 rendered tests and the build;
- Postgres 172; schema 150 checks; check-docs 322 references, 0 problems;
- every existing benchmark group identical (section 5's expectation held); demo 26 of 26;
- a negative matrix of eight mutations, each caught.

Settled during the build, all recorded in the plan:
- a tenant is seeded on first read;
- attaching compares the store's source;
- the dry run re-evaluates both sides;
- field errors carry the schema keyword, not the message;
- orphaned proposals older than five minutes are settled at startup;
- the run's id is derived from the proposal.

The limits in section 6 stand.
