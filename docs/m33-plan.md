# M33 build plan

Status: **Done 2026-12-07, merged to `main`** (S1–S6 below). Approved by the owner on 2026-12-07
(rev 4). Rev 2 tightens S1 after the
owner's review: forged inserts are refused as well as updates, and a change's binding to its
run is fixed when the change is written (see S1, and the crash cases in S3). Rev 3: operator
grants are recorded without a run, and a retried request is defined (S1, S3). Rev 4: a retry
after the first change applied is covered, and a change that would change nothing is refused
(`no_change`, S2 and S3). It implements D1–D10 in
[m33-design.md](m33-design.md), rev 5, approved by the owner on 2026-12-07 with every
recommended option and questions 3 and 4 answered (an approval expires if not applied in time;
the approver's revision is compared whole). No paid model calls: nothing here plans with a
model, and runs are server-written.

## Working rules and verification

Work on a new branch, `governed-roles`, from `main` (M37 with its demo fix, plus the committed M33 design and
this plan). Do not commit, stage or push. The owner reviews and commits each checkpoint.

**Databases.** Migration 0017 and every Postgres test run only on a throwaway database, through
a local script like M37's:
- it runs under bash with `set -euo pipefail`, prints its target, and refuses if the target is
  the dev database;
- it records the dev database's Alembic version before and after; it must stay at 0014;
- `make test-integration` targets the dev database, so it isn't used; the script runs
  `tests/integration` and `tests/contract` against the throwaway instead;
- `make test-schema` makes its own throwaway database and is safe to run;
- the demo's `gawe_demo` and public's databases aren't touched.

**Keycloak.** The live sign-in check (S6) uses the private Keycloak on port 8080 and a
throwaway database, only if the owner starts it.

Run S1–S6 in order and stop for owner review after each, with:
- the diff summary;
- the verification output, with a log in an ignored `bench-results/m33-sN-*.txt`;
- known limitations;
- a suggested one-line commit message.

If verification fails twice on the same step, stop and report. A change to approved semantics
needs a new owner decision; routine details may be settled here and recorded.

At each checkpoint run:
- `make check` (in the background, with `.venv/bin` on `PATH`; about eleven minutes) and
  `make check-docs`;
- every benchmark group, identical to M37's last run: `20261207T001447Z-scripted` 38,
  `…001449Z-integrity` 23, `…001449Z-undo-integrity` 4, `…001451Z-replay` 9,
  `…001452Z-record-changes` 18, `…001453Z-demo` 26, `…001455Z-effects` 32 (38 findings,
  compared with `20261205T024050Z-effects`). The design expects none to move (section 5); a
  step that moves one stops and reports it first;
- `make test-schema` and the throwaway Postgres run when SQL or Postgres code changes;
- `make ui-check` when the UI changes (S5).

## S1. Migration 0017: revisions, the change record and the apply function (D4–D7)

`migrations/sql/0017_people_changes.sql` and its Alembic wrapper.

- **`users.auth_revision`** (bigint, not null, default 0), moved by triggers so no path can skip
  it:
  - a `BEFORE UPDATE OF status` trigger on `users` adds one when the status changes (the first
    sign-in included);
  - an `AFTER INSERT OR DELETE` trigger on `user_roles` adds one to the person's revision. It is
    `SECURITY DEFINER`, because `gawe_app` has no `UPDATE` on that column and gets none;
  - `gawe_app` can't set it: no grant, and a guard trigger refuses a change to it that didn't
    come from these triggers.
- **`approvals.decider_revision`** (bigint, null), guarded on both paths, since `gawe_app`
  already has table-wide `INSERT` and `UPDATE` on `approvals`:
  - **insert:** a `BEFORE INSERT` trigger refuses a row with any of `decision`, `decided_by`,
    `decided_at` or `decider_revision` set. Every approval starts undecided (the store already
    inserts them that way, so nothing existing changes);
  - **update:** a `BEFORE UPDATE` trigger sets `decider_revision` from the decider's
    `auth_revision` when `decision` goes from null to a value, ignoring any value the statement
    supplied, and refuses any later change to it or to the decision.
- **`people_changes`**, as D7: `id`, tenant, subject (null for a new invite), `email` (invites),
  `kind` (`invite`, `roles`, `disable`, `enable`), `display_name`, `roles_added`,
  `roles_removed` (sorted text arrays), `needs_approval` (generated from the content: true if
  anything is added), `base_revision` (null for a new invite), `proposed_by` (null for an
  operator), `source` (`api` or `operator`), `run_id`, `approval_id` (unique where not null, set
  only by the function), `state`, `code`, `created_at`, `settled_at`.
  Checks: an invite has an email and no base unless the subject exists; `roles` has at least one
  role added or removed; `run_id` is present exactly when `source = 'api' AND needs_approval`
  (an operator's invite, enable or grant is recorded without a run; the database owner doesn't
  bypass a `CHECK`); `applied` has
  `settled_at`.
- **The binding is fixed when the change is written.** There is no later "record the run"
  step, so nothing about the binding is ever updated:
  - the change's `id` is chosen first, and its run id is derived from it
    (`uuid5(namespace, change_id)`, as M30 derives a settings run's id), so `run_id` is written
    in the same insert, before the run exists;
  - the step is the run's server-written step `apply`, and its resolved arguments carry the
    change's id. The action hash already covers the run id, the step and the arguments
    (`core.canonical.action_hash`), so it isn't stored on the change: the function reads it
    from the step and the approval;
  - `run_id` has no foreign key (the run is created after the change); the function joins
    `runs`, `steps` and `approvals` and refuses `approval_missing` if any is absent or the step's
    arguments name another change.
- **Insert guard:** a `BEFORE INSERT` trigger on `people_changes` refuses, from `gawe_app`, a row
  that isn't `proposed` or that has `approval_id`, `code` or `settled_at` set. Operator commands
  run as the database owner and may insert `applied` rows with `source = 'operator'`; `gawe_app`
  can't insert `source = 'operator'`.
- **Its state trigger:** only `proposed` → an end state; values and the binding never change;
  `gawe_app` may set every end state except `applied`, which only the function sets.
- **One open invite per email:** a unique index on `(tenant_id, lower(email))` where
  `kind = 'invite' AND state = 'proposed'`.
- **`people_lock_tenant(tenant)`** (`SECURITY DEFINER`): `SELECT … FROM tenants … FOR UPDATE`,
  so the API can take D4's tenant lock without an `UPDATE` grant on `tenants`.
- **`apply_people_change(change_id)`** (`SECURITY DEFINER`, owned by the migration's role,
  `search_path` pinned): D6's checks in D6's order, under the tenant lock then the person's row
  lock; raises one fixed code per failed check (`already_applied`, `not_proposed`,
  `approval_required`, `approval_missing`, `approval_rejected`, `approval_expired`,
  `approval_mismatch`, `approval_reused`, `approval_void`, `self_approval`, `person_changed`,
  `unknown_role`, `not_a_person`, `no_governing_pair`, `no_change`); on success applies, marks the change
  `applied` and returns the person's new revision.
- **Known roles in the database:** the function takes the list of grantable roles from a table,
  `grantable_roles (tenant_id, name)`, which the API writes at startup from the known-roles list
  (S2). The function refuses to grant a name not in it.
- **Grants:** `EXECUTE` on the two functions to `gawe_app`; `SELECT, INSERT` on `people_changes`
  and `UPDATE (state, code, settled_at)`; `SELECT, INSERT, DELETE` on `grantable_roles`. Nothing
  on `user_roles`, `roles`, `users.status` or `users.auth_revision`.
- **Downgrade** drops all of it and revokes the grants.
- **SQL tests** (`tests/sql/test_people_changes.sql`, run by `make test-schema`):
  - every revision trigger (status, a role added, removed, the first sign-in), and `gawe_app`
    unable to set a revision, `decider_revision`, `user_roles` or a status directly;
  - every refusal code of the function, one case each, including a decider disabled then
    enabled, a role removed then restored, an unrelated role granted, an approval for another
    step or hash, an addition with no approval, a second invite for one email, a second apply;
  - the governing pair: one person holding both roles isn't a pair; removing the second
    `security_admin` refused;
  - the state trigger: no move back, no value change, `gawe_app` can't set `applied`;
  - **forged inserts**, as `gawe_app`: an approval inserted already decided, with a decider, a
    decision time or a `decider_revision`; a change inserted `applied`, `superseded` or with an
    `approval_id`, `code` or `settled_at`; a change inserted with `source = 'operator'`; a change
    from the API whose `run_id` doesn't match `needs_approval` (an addition without a run, a
    removal with one). Each refused, beside the matching update tests;
  - **operator rows:** as the database owner, an operator invite, enable and role grant inserted
    `applied` with `source = 'operator'` and no run, accepted; the same rows with
    `source = 'api'`, refused;
  - **forged updates:** setting `decider_revision` by hand is overwritten on decision and refused
    after it; changing a change's `run_id` or values refused.

Verification: `make test-schema`, migration 0017 down and up on the throwaway database, the dev
database still at 0014.

### S1 done (2026-12-07)

Settled here:
- **Refusals** raise SQLSTATE `GP001` with the code as the message, so S2 maps them without
  parsing text. `invite_pending` isn't a function code: it's the open-invite index's unique
  violation (`23505`), mapped by the store.
- **`approval_required` and `approval_missing`:** `approval_required` is a change that needs
  approval and has no run (only an operator row left `proposed` can be one, since the API's
  rows must have a run). `approval_missing` is no run, no step `apply` naming this change in the
  run's current plan, no approval, or an approval still undecided. The approval is found through
  the step, so an approval for another step is never found: it reads as `approval_missing`, not
  as a mismatch.
- **`approval_reused`** can't be reached through the API: each change has its own run, step and
  approval. It stays as the backstop, tested with a hand-inserted row naming the approval.
- **`grantable_roles` has no `DELETE` grant.** `tests/sql/test_app_role.sql` already refuses
  `DELETE` on any table for the app role. The API rewrites a tenant's list through
  `people_set_grantable_roles(tenant, names)` (`SECURITY DEFINER`); the app role may only read
  the table.
- **The tenant lock is `FOR NO KEY UPDATE`**, not `FOR UPDATE` (the open point below).
  `FOR UPDATE` would also block the `FOR KEY SHARE` every foreign key to `tenants` takes, so
  inserting a run in that tenant would wait for a people change. A two-session check shows a run
  is inserted while a change holds the lock, and a second change waits.
- **Approval insert guard:** a `decider_revision` is refused from anyone; a decision, decider or
  decision time only from the app role. The owner's own fixtures (`tests/sql/test_schema.sql`)
  insert decided approvals, and the owner is trusted.
- **The revision guard** refuses a direct set from any role, the owner included: only the role
  trigger, one level down, moves it.
- **Applying:** enable makes a person active if linked, else invited again, as the operator
  command does; disable revokes their open sessions in the same transaction; a re-invite applies
  only to someone still invited and never linked (else `person_changed`), and may set the
  display name.
- **More checks on the record** than the plan listed: roles sorted and once each (a trigger,
  `23514`); added and removed disjoint; `proposed_by` present exactly for `source = 'api'`;
  `settled_at` present exactly when not `proposed`; a code required for `refused` and absent for
  `proposed` and `applied`; `approval_id` only when `applied`; a display name only on an invite,
  shaped as migration 0015's.
- **`people_governing_pair(tenant)`** is its own function, callable by the app role, so S2's
  advisory check and the function use the same query.

Verification (logs in `bench-results/m33-s1-*.txt`):
- `make test-schema`: 318 checks (228 before, 90 new), every refusal code covered;
- a mutation check on a throwaway database: removing the decider-revision check, the pair check,
  the hash check or the "different people" join each fails a named test;
- migration 0017 up, down to 0016 (every column, table, function and trigger gone) and up again
  on `gawe_m33`; `tests/integration` and `tests/contract` there: 278 passed, 1 skipped; the dev
  database at 0014 before and after;
- `make check`: 4556 passed, 231 skipped, 11 xfailed (the same as before S1, which adds no Python);
- `make check-docs`: 528 references, 0 problems;
- benchmarks identical to M37's last run: scripted 38, integrity 23, undo-integrity 4, replay 9,
  record-changes 18, demo 26, effects 32 (same findings).

## S2. Known roles, guards and the operator commands (D3, D4, D5, D7)

- **No-op normalization:** proposal-time code drops roles already held from `add` and roles not
  held from `remove`, and refuses `no_change` if nothing remains (S3 has the retry cases). The
  database function also refuses an empty change, as a backstop.
- **Known roles:** `gawe.auth.known_roles(bundle_rules) -> frozenset[str]`: the engine's own
  (`admin`, `security_admin`, `case_manager`) plus every `approver_role` in the loaded rules.
  Computed at startup and written to `grantable_roles` for each tenant.
- **`gawe.auth.people_changes`:** the change model (kind, values, base), and the proposal-time
  checks in Python: known roles, people only, same tenant, never the subject, the pair, and
  "needs approval" from content (D2). These are advisory; the function's are the ones that count,
  and a test runs every case through both and compares the codes.
- **`PostgresPeopleChanges`** (`gawe.db.people_changes_store`): propose (records the base
  revision, or absent for a new invite), settle, list by subject and state, the change by id,
  apply (calls `people_lock_tenant` and `apply_people_change` in one transaction), and the
  members list (people, status, roles).
- **Operator commands** (`gawe.admin.commands`): `invite`, `roles`, `disable` and `enable`
  take the tenant lock first, check the pair after the change and refuse to break it unless
  `--allow-no-governing-pair`, and record a `people_changes` row (`source = 'operator'`,
  `applied`) in the same transaction. A tenant's first admin needs the flag; the error says so.
  `link`, `add-service` and `prune` are unchanged.
- **Tests** (`tests/contract`, on the throwaway database):
  - the Python checks and the function agree on every case;
  - two admins disabling two different `security_admin`s at once: one refused
    `no_governing_pair` (a barrier test like M36's race helper);
  - an operator `disable` and an API removal racing: serialized by the tenant lock;
  - a first sign-in racing a pending change: the change is superseded, no deadlock;
  - operator commands record their changes and move revisions; refuse to break the pair
    without the flag.

### S2 done (2026-12-07)

Settled here:
- **A fix to S1's migration:** the owner-rights functions pinned `search_path` to `public`, but
  the contract tests apply migrations into a schema of their own, where the functions couldn't
  find their tables. 0017 now pins each one to the schema it is created in (`public` in
  production), with `pg_temp` last; a schema test checks it. 0017 isn't deployed anywhere yet.
- **Known roles** take the engine's own, every approver role in the loaded rules, and also the
  roles the loaded tools require and the roles that mark a prepared action done:
  `known_roles(approver_roles, required_roles, prepare_only_roles)`. Each of those is something
  that checks the role, which is the design's test (D4); startup already gathers the same set
  for the prepare-only check.
- **Proposal-time codes** beyond the function's: `unknown_person` (another tenant's user looks
  the same), `self_change` (the proposer is the subject, D3), `bad_role_name`, `bad_email`,
  `bad_name`, `bad_request` (a field that doesn't belong to the kind), `already_linked`,
  `person_disabled` and `already_active` for an invite of someone who can't be invited (enable
  them, or change their roles), and `invite_pending`, mapped from the open-invite index. The
  codes both sides give (`unknown_role`, `not_a_person`, `no_governing_pair`, `no_change`) agree
  in a contract test that runs each case through both.
- **The store** (`gawe.db.people_changes_store`) proposes under the tenant lock, so the members
  it checks against can't move while it records. `apply` calls the function alone: the function
  takes the tenant lock itself, first.
- **Operator commands:** `invite`, `roles`, `disable`, `enable` and `disable_user` take the
  tenant lock first, record what they actually changed (a role already held, or a status already
  set, isn't recorded; a role added and removed in one command cancels out), and refuse with
  the flag's name when no pair remains. The check is "a pair after the change", as planned, so a
  tenant without a pair needs the flag for any of them, not just the first admin. Disabling a
  service isn't recorded: people changes are about people. The CLI has
  `--allow-no-governing-pair` on the four commands; existing tests and `scripts/oidc_dev.py`
  pass it, since their tenants have no pair. `docs/oidc.md` shows first setup with the flag (the
  rest of the docs wait for S6).

Verification (logs in `bench-results/m33-s2-*.txt`):
- unit: 43 new tests of the proposal checks;
- contract, on the throwaway database: 25 new (recording, the open-invite refusal, settling,
  listing, applying, nine cases where the Python checks and the function must agree, three races
  under the tenant lock, operator recording and the flag); `tests/integration` and
  `tests/contract` 303 passed, 1 skipped; migration 0017 down and up again; the dev database at
  0014 before and after;
- `make test-schema`: 319 checks;
- `make check`: 4599 passed, 256 skipped, 11 xfailed (43 new unit tests; the 25 new Postgres tests are among the skipped there and run on the throwaway database above);
- `make check-docs`: 528 references, 0 problems;
- benchmarks identical to M37's last run (scripted 38, integrity 23, undo-integrity 4, replay 9,
  record-changes 18, demo 26, effects 32).

## S3. The people run (D1, D2, D3, D5, D6, D7)

- **The tool:** `gawe.people.apply`, trusted-only, server-written like `gawe.settings.apply`, in
  `gawe.api.people_runs` (modelled on `settings_runs`): a `people` profile, the plan's one step,
  preparation that checks the change is still `proposed` and its base still holds (refusing
  early with the same codes), and an implementation that calls `apply_people_change`.
- **The engine rule:** `gawe-people-change-needs-security` in `core/policy/builtin.yaml`, beside
  the settings rule, and the startup check that no app rule can loosen it (as M30's).
- **Never the subject:** deciding a people approval refuses a decider who is the subject
  (`self_approval`), in `ApprovalService.decide`, before the decision is written. The inbox
  doesn't offer it to them.
- **Immediate removals:** a change that only removes roles or disables is applied in the request,
  through the same function, without a run (`run_id` null), and recorded `applied` or `refused`.
- **The read-back** reads the change row by id: `applied`, by this run, step and approval, with
  the approved values. It never compares the person's current roles (D6). A change applied by
  another step is a disagreement; one still `proposed` is not done.
- **Creating a change and its run.** The API inserts the change (with its derived `run_id`),
  then starts the run under that id with the server-written plan, as `SettingsRuns` does.
  Deriving the run id from the change id makes starting the run repeatable for that change:
  recovery or a retry inside the server finds the same run instead of making a second. It does
  not make a retried `POST` find the original change, and M33 adds no request key for that:
  - a client that lost the response and posts again makes a second proposal, judged against
    the person as they are when it arrives;
  - **retry while the first is still open:**
    - a new invite: refused `invite_pending`; the client can list open changes to find the first;
    - a change to an existing person: both bind the same revision, so at most one can apply; the
      other ends `superseded` (`person_changed`). An approver may see both meanwhile;
  - **retry after the first applied:** it binds the newer revision, so the rule above doesn't
    stop it. What happens depends on what's left to do:
    - a new invite: the email now exists, so it's a re-invite of that person. If they're still
      invited and unlinked with the same roles, it's a no-op (below); if they've signed in, it's
      refused (`already_linked`, as the operator command refuses);
    - a role change or a disable or enable: if the person already is as the change asks, it's a
      no-op (below); if something else changed in between, it's an ordinary new proposal for
      whatever is still different.
  - **No-op changes are refused, not recorded.** When a proposal is made, roles to add that the
    person already holds and roles to remove they don't hold are dropped, and disabling someone
    already disabled or enabling someone already active is nothing. If nothing is left, the
    request is refused `no_change` (`422`, no change row, no run); if something is left, the
    proposal covers only that. The function can't meet a no-op later: the base revision check
    refuses any change whose person moved since it was proposed.

  Tests for each: a lost response retried before the first applies (an invite, a role change),
  and after it applies (the same invite, the same role change, a disable), ending with one
  applied change and the retry refused `invite_pending`, superseded, refused `no_change`, or
  refused `already_linked`; a mixed retry where part was already done proposes only the rest.

  Three crash cases, each with a test:
  - **the change is written, the run never created:** the run id is recorded but no `runs` row
    exists. The sweep (and startup) cancels the change after five minutes (`orphan_no_run`);
  - **the run exists but never got its plan or step:** the existing interrupted-run resume drives
    it, as for any run; if it can't (no plan), the run fails and `finished` settles the change
    `cancelled`;
  - **the run ended but the change wasn't settled** (`finished` missed): settled from the run's
    outcome by the sweep.

  There is no "run exists but the change doesn't name it" case: the link is in the insert.
- **Recovery:** unchanged engine code. A test kills the step between the function's commit and
  the step's success and checks that recovery reads back without calling the function, after the
  approval has expired and the person has changed again.
- **Settling:** `PeopleRuns.finished(run)`, called where `SettingsRuns.finished` is, maps how
  the run ended to `rejected`, `expired`, `cancelled`, `superseded` or `refused` (D7).
- **The sweep job:** a `people_changes` job kind (`JobHandler` plus `Scheduler` plus
  `OverdueProbe`) in `gawe.maintenance.people`: drives people runs whose approval has expired,
  cancels changes older than five minutes whose run doesn't exist, settles changes whose run
  ended; its overdue count is
  open changes past their approval's expiry by more than two intervals. Startup recovery runs the
  same pass once.
- **Audit:** the run's events, as for settings (`people.proposed`, the approval events,
  `people.applied` or the step's failure), with ids and codes, never emails.
- **Tests:** the engine rule can't be loosened; the subject refused on decide and on apply; a
  mixed add-and-remove change needs approval; an immediate removal; each way a run ends settles
  its change; an expired undecided approval settled by the sweep on the next tick; an orphan
  cancelled; the overdue count with the sweep stopped; recovery as above; a second invite for
  the email accepted after each settlement.

### S3 done (2026-12-07)

Settled here:
- **The sweep's jobs are tenant-scoped.** The `maintenance_jobs` scope check from 0007 allowed
  only `daily_review` without a run; 0017 now allows `people_changes` too (its downgrade deletes
  those jobs and puts the old check back). 0017 isn't deployed anywhere yet. Two schema checks.
- **One job per change and case**, with an id fixed by the change and the reason (`orphan`,
  `ended`, `expired`), due from the change's `created_at`, so racing sweeps add it once and a
  change that needs nothing adds no rows. A job whose change is still open after processing
  (its run is being driven in the background) returns `pending_continuation`.
- **An immediate change never applied** (a crash between recording and applying) is an orphan
  too: cancelled `orphan_not_applied` after five minutes, as one without its run is
  `orphan_no_run`.
- **The read-back returns the recovered reply** (`change_id`, `state`), so a lost reply is
  rebuilt from the change row and not by applying again. The person's revision after the apply
  is in the live reply only (the change row doesn't keep it), so the output schema has it as
  optional.
- **A new invite's person is a fact, not a compared value.** The function records the person it
  creates on the change, so the change's `subject` moves from null to that id. The read-back
  compares the approved null and reports the id as a fact. The first version compared it and
  blocked every new invite; a retry test caught it.
- **Never the subject** is a subject resolver on `ApprovalService` (`subjects`, `add_subjects`,
  `subject_of`), so the refusal (`self_approval`, audited `approval.refused`) and the inbox both
  ask the same question. Only people approvals have a subject.
- **Turned on with OIDC only** (D9): `postgres_stores(engine, people=True)` when `GAWE_AUTH` is
  `oidc`, in the API and in the maintenance process. With it off the tool, rule, sweep and
  resolver aren't loaded, and `propose_people_change` is not found.
- **Grantable roles** (`known_roles`) are written for every tenant at startup.

Found and fixed (before M33, every profile; the owner chose to fix it before S4): **cancelling
a run with an open approval failed on Postgres.** `close_for_run` records the system as the
decider, but `decided_by` is a user id with a foreign key to `users`, so the cancel raised after
the run was already `cancelled`; the outcome record and `finished` never ran. A run ending
through `_finish` with an approval still open took the same path. Migration **0018**
(`0018_system_closures`) adds `approvals.closed_by_system`: a system closure is a rejection with
no user, the reason code as its comment, and final like any decision (0017's decision guard now
keeps the flag fixed too). The store writes the system actor that way and reads it back as
`gawe.system`, as the in-memory store does. 0018's downgrade refuses while any system closure
exists, because 0017 can't hold one and a decision is never rewritten. Tests: seven schema
checks, a store contract test (both backends), and the people cancel test (`cancelled`
`run_cancelled`, the approval gone from the inbox and refused if decided later).

Verification (logs in `bench-results/m33-s3-*.txt`):
- unit: 2 new (the subject refusal, the people rule can't be loosened);
- contract, on the throwaway database: 18 new in `tests/contract/test_people_flow.py` (the run
  end to end with read-back agreement, the subject refused and not offered, a mixed change, an
  immediate removal and one the function refuses, rejected, superseded, a decider changed after
  deciding, the expired approval settled on the next tick with the overdue count, orphans, a run
  that ended unsettled, a run without its plan resumed, a crash after the apply read back without
  a second apply, retries before and after the first applies, a mixed retry, a cancelled run
  settling its change and closing its approval), and the system closure round trip in the store
  contracts; `tests/integration` and `tests/contract` 322 passed, 1 skipped; migrations 0018 and
  0017 down and up again, and 0018's downgrade refused with a system closure present
  (`m33-s3-downgrade.txt`); the dev database at 0014 before and after;
- `make test-schema`: 328 checks;
- `make check`: 4602 passed, 274 skipped, 11 xfailed (2 new unit tests and the in-memory side of the closure contract test);
- `make check-docs`: 528 references, 0 problems;
- benchmarks identical to M37's last run (scripted 38, integrity 23, undo-integrity 4, replay 9,
  record-changes 18, demo 26, effects 32).

## S4. The API (D8)

- `GET /v1/people/members` (`admin`, `security_admin`): people with status and roles, newest
  first, tenant only, never scripts.
- `POST /v1/people/changes` (`admin`): `{kind, email?, user_id?, name?, add?, remove?}`. `201`
  with the change and its run when it needs approval; `202` with the applied change when it
  doesn't. Refusals are `422` with their codes; `409` for `invite_pending` and
  `person_changed`. The response's preview: roles before and after, and for an addition, which
  rules name the added roles and that the person would read every run in the tenant.
- `GET /v1/people/changes?subject=&state=` and `GET /v1/people/changes/{id}` (`admin`,
  `security_admin`).
- The approval view for a people step carries the change (typed fields only: kind, the person's
  email and user id, roles added and removed, base revision); `free_text_fields` is empty.
- Every route refuses in token mode with one fixed message (D9); `GET /v1/profile-inputs` and
  `/v1/profiles` don't list `people`.
- **Tests** (`tests/api`): roles per route; another tenant's person indistinguishable from an
  unknown one; no email in an error; token mode refused; the preview; the approval view.

### S4 done (2026-12-07)

Settled here:
- **Routes:** `GET /v1/people/members`, `POST /v1/people/changes`, `GET /v1/people/changes`
  (`subject`, `state`, `limit` up to 100) and `GET /v1/people/changes/{id}`. Reading is for
  `admin` and `security_admin`; proposing for `admin`. A service is refused all four by the M32
  route list (none is on it).
- **Members** come newest first (`users.created_at`, then id); services aren't listed.
- **The body** is `{kind, email?, user_id?, name?, add?, remove?}` with unknown fields refused;
  which fields belong to which kind stays the service's check (`bad_request`).
- **Refusals** answer `{code, message}` with the message being the code: never the detail,
  never an email. `invite_pending` and `person_changed` are `409`, every other code `422`.
  Another tenant's person and a made-up id give the same body (`unknown_person`).
- **Token mode:** every people route answers `404` `people_need_oidc` with one fixed message,
  whoever asks. `people` joins `undo` and `settings` as a profile only the server starts: never
  listed, and a request to start one is refused like an unknown profile (so an app profile with
  that name can't be started either).
- **The preview** is built from the person just before the proposal: roles before and after,
  each added role's uses (the rules it approves for, with their reasons; the tools that require
  it; the prepare-only tools it marks done), gathered at startup from the same sources as the
  grantable roles, and `reads_every_run`, true for an invite or an enable (every active person
  reads every run in the tenant; nobody else gains that).
- **The approval** shows the change's values as typed fields (the plan args: change id, kind,
  person's user id, roles added and removed, base revision); nothing is free text. The email and
  name are in the preparation (`people_change`), not the args, so they aren't in the action
  hash. A role change used to carry no email there, since only invites record one on the
  change: the preparer now takes it from the person, who can't have changed since the proposal
  without failing the base check.

- **Route inventories:** the four routes are on the people-only list (a service gets `403`) and
  on the controls list beside the settings routes, with why.

Verification (logs in `bench-results/m33-s4-*.txt`):
- `tests/api/test_http_people.py`: 14 (token mode: every route, every role, one answer; `people`
  never offered or started; unknown body fields and kinds refused);
- `tests/contract/test_people_api.py`: 12 on the throwaway database (roles per route including a
  service, members newest first and tenant only, 201 with run and preview, 202 applied, an
  invite's preview, another tenant's person the same as nobody, refusals without emails, the
  history's filters and lookups, the approval's typed fields and decision);
  `tests/integration` and `tests/contract` 334 passed, 1 skipped; migrations down and up again;
  the dev database at 0014 before and after;
- `make test-schema`: 328 checks (no SQL changed);
- `make check`: 4616 passed, 286 skipped, 11 xfailed;
- `make check-docs`: 528 references, 0 problems;
- benchmarks identical to M37's last run (scripted 38, integrity 23, undo-integrity 4, replay 9,
  record-changes 18, demo 26, effects 32).

## S5. The UI (D8)

- **People page** (`ui/app/people`), for `admin` and `security_admin`: the members table (name,
  email, status, roles), a propose form per person and for an invite, the change history, and a
  notice when the tenant has no governing pair or the API runs in token mode.
- **`PeopleChangeCard`** in the approval inbox, like `SettingsChangeCard`: the person, before and
  after, the proposer, each with the email or user id beside the name (M36).
- **Tests:** model tests for the card and the form's validation, render tests for the page and
  the card.

### S5 done (2026-12-07)

Settled while building:

- **No list of grantable roles in the UI.** The API has no route for it, and S4 is closed. The
  roles field is free text with suggestions (the engine's roles and every role someone holds);
  the API refuses a role nothing loaded uses (`unknown_role`), and the page says so in words.
- **The governing-pair notice is computed from the members,** with the same rule as the API. The
  API stays the check: the page only hides the forms when there is no pair.
- **Refusals in words, from the code only.** The API sends no email or name with a refusal, so the
  UI's words have none either; a test checks every code has words and none has an `@`.
- **The form is read by a pure helper** (`readPeopleForm`), so the model tests cover it: only the
  fields that belong to the kind are sent.
- **The card's proposer** is labelled from the inbox's people lookup (M36): name, with the email or
  the user id beside it. The person comes from the preparation, with the same rule.
- **No change form on your own row.** The API refuses `self_change` anyway; the page says another
  admin changes you.

Verification: `make ui-check`: typecheck, 168 model tests (17 new) and 95 render tests (14 new),
build with `/people`; `make check-docs`: 528 references, 0 problems. No Python changed, so
`make check` and the benchmarks weren't run again. Not checked in a browser against a running
API in OIDC mode: that is S6's live check.

## S6. Docs, threat model, negative matrix and live check

- **Threat model:** rows for escalation through a proposal (self-grant, the approver as subject,
  an unknown role), lockout (the pair, the tenant lock), a stale change (revisions, the absent
  base), a revived approval (the decider's revision) and the database function as the backstop,
  each naming its tests; the "Not covered yet" line drops "role changes outside operator
  commands".
- **Docs:** oidc.md (people through the API; the operator commands for recovery and first setup;
  the flag), api.md (the routes, codes, states and the sweep job), roadmap (the M33 row and Next),
  both completion records.
- **Negative matrix:** each check removed in turn must fail a test: the tenant lock, the pair, the
  revision check, the absent-base check, each approval check (step, hash, role, expiry, reuse,
  decider revision, proposer, subject), "needs approval" from content, the open-invite index, the
  state trigger, the read-back reading the change and not the person.
- **Live check** (only if the owner starts Keycloak and names a throwaway database). The test
  realm has two people, alice and bob; S6 adds a third, carol, to `keycloak/gawe-realm.json`.
  Operator commands make alice `admin` and bob `security_admin` (the first pair, with the flag).
  Alice invites carol with `legal_reviewer`, bob approves, carol signs in and has the role; alice
  removes it at once and carol's next request doesn't have it; a second invite for carol while
  the first is open is refused.

### S6 done (2026-12-07)

- **Threat model:** rows T71 (escalation through a proposal), T72 (lockout), T73 (a stale
  change), T74 (a revived or reused approval) and T75 (around the governed path: direct writes,
  forged or edited changes, a crash applying twice), each naming its tests; T73–T75 are also
  under integrity. "Not covered yet" drops role changes and names removing people instead.
- **Docs:** api.md has a "Changing people (M33)" section (kinds, flow, preview, change and member
  shapes, states, codes, the pair, the sweep, retries), the four routes in the endpoint table,
  and `people_changes` as the sweep's fourth job kind. oidc.md: the first pair by operator
  command, then the People page; disabling from the page; limits. README's sign-in paragraph.
  Roadmap: the M33 row, the Next text, the Pilot-ready line and two known limits. The design's
  status.
- **Negative matrix** (log: `bench-results/m33-s6-negative.txt`), each case on a copy of the
  working tree after a passing control (186 tests: the M33 unit, API and Postgres tests, and the
  schema tests), against the throwaway database `gawe_m33`. 25 mutations, all caught:

  | Mutation | Caught by |
  |---|---|
  | tenant lock removed from the function | `test_two_admins_disabling_two_security_admins_at_once`, `test_an_operator_disable_waits_for_an_api_removal` |
  | pair check removed from the function | the SQL pair cases, `test_the_python_checks_and_the_function_agree`, the race above, `test_a_removal_the_function_refuses_is_recorded_refused` |
  | pair check removed from the proposal | the unit pair tests, `test_the_python_checks_and_the_function_agree` |
  | revision check | the SQL case, `test_a_person_changed_before_approval_is_superseded`, the sign-in race, the retry test |
  | absent-base check | the SQL case |
  | the step names the change | the SQL case (new: see below) |
  | the step's key and tool | the SQL cases (new) |
  | hash; role; expiry | one SQL case each |
  | reuse check; reuse check and its unique index | the SQL case, both |
  | decider revision | the SQL case, `test_a_decider_changed_after_deciding_voids_the_approval` |
  | proposer; subject (function) | one SQL case each |
  | subject (decision) | `test_nobody_decides_a_change_to_their_own_access`, `test_the_subject_is_never_offered_nor_allowed_to_decide` |
  | "needs approval" from content, column; Python | 26 and 25 tests |
  | open-invite index | the SQL case and three Python tests |
  | state trigger: a settled change; only the function applies | one SQL case each |
  | read-back reads the person | `test_a_crash_after_applying_is_read_back_not_applied_again` |
  | self change at proposal | `test_nobody_proposes_a_change_to_themselves` |
  | known roles at proposal | `test_unknown_roles_cant_be_granted_but_can_be_removed`, the agreement test |
  | known roles in the function | the SQL case, the agreement test |

- **Settled here:**
  - **Two step checks were not caught** in the first run (`bench-results/m33-s6-negative-first.txt`):
    removing the check that the step names this change, or the step key and tool check. The SQL
    case "a step whose arguments name another change" ran with the approval still undecided, so
    it was refused for that reason whichever check ran. Now the approval is decided first, and
    two new cases (another step of the run, another tool's step) cover the key and the tool.
    Schema checks: 330 (two new).
  - **The read-back test now removes the granted role** when the person changes again, beside
    adding `admin`. Before, a read-back that checked the person still held the role would have
    passed it. This was changed before the matrix ran, so the first run doesn't show the old test
    missing it; it is an argument, not a measurement.
  - **The tenant lock was already tested** by the two race tests; S1's two-session script isn't
    needed for it.
- **Live check** (2026-12-07, Keycloak 26.8.2, the container recreated so the realm with Carol
  was imported): `tests/live/test_people_keycloak.py` passed on the Postgres stores. Alice and
  Bob, made `admin` and `security_admin` by operator commands with the flag, signed in; Alice
  invited Carol with `legal_reviewer` (201, the preview says she'd read every run); a second invite
  was refused `invite_pending`; Alice's inbox was empty and Bob approved; Carol's first sign-in had
  the role; Alice removed it (202) and Carol's next request, on the same session, had none. M32's
  seven live tests passed in the same run. It ran on the throwaway database `gawe_m33`, created
  and dropped around it (`make test-oidc-live` itself points at `GAWE_DB_NAME`); the dev database
  was at 0014 before and after. Log: `bench-results/m33-s6-live.txt`.

Verification (logs in `bench-results/m33-s6-*.txt`): `make check` 4616 passed, 287 skipped (the
new live test), 11 expected failures; `tests/integration` and `tests/contract` on `gawe_m33` 334
passed, 1 skipped, migrations down and up, the dev database at 0014 before and after; `make
test-schema` 330 checks; `make check-docs` 559 references, 0 problems; benchmarks identical to
M37's (scripted 38, integrity 23, undo-integrity 4, replay 9, record-changes 18, demo 26, effects
32). No code under `src/` changed in S6.

Merged (2026-12-07): S6 committed and `main` fast-forwarded to it.

## Open points, to settle during the build and record here

- **Settled in S1:** the tenant lock is a row lock on `tenants`, `FOR NO KEY UPDATE`, not an
  advisory lock. Nothing else locks `tenants`; `FOR UPDATE` would have blocked foreign-key checks
  to it.
- **Settled in rev 2:** the change stores its run id, not the action hash; the function reads
  the hash from the step and the approval, and checks the step's arguments name the change. The
  design's D6 says the change "names its run, step and action hash": the run is named directly,
  the step by the run's fixed step `apply`, the hash through them. Same checks, no binding that
  can be written later.
- Where `grantable_roles` lives if apps can change between restarts: the API rewrites it at
  startup, so a role dropped from the rules stops being grantable on the next start. Roles
  already held stay until removed (D4).

Suggested commit for this plan: `docs: M33 build plan`
