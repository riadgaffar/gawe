# M30 build plan

Status: **Done.** Plan approved by the owner on 2026-11-27, with its one migration; S1–S7 built,
committed and merged to `main` on 2026-11-28. It implements D1–D9 in
[m30-design.md](m30-design.md), approved by the owner on 2026-11-27, each with the recommended
option. No paid model calls.

## Working rules and verification

Work on the branch `self-service-config`. Do not commit, stage or push; the owner reviews and
commits each checkpoint. No live model calls and no real connectors.

**One migration is planned** (S1: 0013, the `tenant_settings_versions` table with its trigger, and
a nullable `settings_version` column on `runs`). Approving this plan approves that migration. It
is tested with `make test-schema` and an Alembic upgrade and downgrade on a throwaway database
only, proved by name before Alembic runs (`scripts/seed_dev.sql`, `GAWE_APP_DB_PASSWORD` unset).
Any other migration, or an engine change beyond what's listed, stops for the owner first.

Run S1–S7 in order and stop for owner review after each, with:
- the diff summary;
- the verification output, with a log in an ignored `bench-results/m30-sN-*.txt`;
- known limitations;
- a suggested one-line commit message.

If verification fails twice on the same step, stop and report. A change to approved semantics
needs a new owner decision; routine details may be settled here and recorded.

At each checkpoint run:
- `make check` and `make check-docs`;
- every benchmark group with identical records: `bench scripted` (38), `bench integrity` (23 and
  undo 4), `bench replay` (9), `bench record-changes` (18), `bench demo` (24 until S6 adds to
  it). A step that moves one reports it first;
- `make test-integration` when Postgres code changes, and `make ui-check` when the UI changes.

## S1. Versions and a run's version (D3, D5, D6, D7)

- **Migration 0013:**
  - `tenant_settings_versions`: tenant, app, version (from 1, unique per tenant and app), state
    (`proposed | active | rejected | superseded | retired`), values (JSON), `values_sha256`,
    `base_version`, `proposed_by`, `decided_by`, the applying `run_id`, the dry run's summary
    (JSON), times;
  - a trigger that refuses any change to values, their hash, the version or the base, and any
    state change other than proposed → active, rejected or superseded, and active → retired;
  - at most one active version per tenant and app (a partial unique index);
  - `gawe_app` gets SELECT, INSERT and UPDATE, no DELETE;
  - `runs.settings_version`, nullable.
- **The store** (`gawe.core.settings_versions`): a protocol, a memory store and a Postgres store
  with one contract, including `activate(tenant, app, version, base)`. It retires the old version
  and activates the new one in one transaction, and refuses with a conflict if the base is no
  longer active.
- **`TenantSettings` reads versions:**
  - `for_run(run)` gives the run's own version, or the active one for a run without a version
    (from before M30);
  - `for_tenant` gives the active one;
  - values are checked against the schema again when read, so a stored value the current code
    can't accept fails closed.
- **Runs record their version:** a new run stores its tenant's active version at creation, and
  its `run.created` audit event carries it.
- **Seeding (D6):** at startup, each tenant the file names and each tenant that has runs or
  versions gets version 1 if it has none. Tenants with no version read the file's values or the
  defaults, as today. A file that differs from an active version is logged by tenant and ignored.
  Memory stores seed on every start.
- The apps' variables and M27's captured variables read `for_run`. The next-day review
  re-evaluates with the run's version.

Tests:
- the store contract on memory and Postgres: numbering, a single active version, the conflict on
  a moved base, every refused transition;
- the SQL trigger and grants (`tests/sql`);
- a run keeping its version across a pause, a restart and a resume while the active version
  changes;
- the review not flagging a change made after the run started;
- seeding: a new tenant, a file that differs, memory stores;
- every benchmark identical.

Suggested commit: `feat(settings): versioned tenant settings, and each run keeps its version`

## S2. The settings run (D1, D2)

- **The tool** `gawe.settings.apply` 1.0.0: engine-level, trusted-only, registered in every
  app's bundle by `assemble`.
  - Arguments: app, version, base version and `values_sha256`. The values themselves are in the
    stored proposal, so the action hash binds them through their hash.
  - The preparer reads the proposal and puts the was/now fields in the approval's preparation.
  - The executor applies the version through the store's `activate`.
  - The read-back reads the active version and requires the right version and hash.
- **The profile** `settings`: the server writes its one-step plan; the public run route refuses
  it, as it refuses `undo`.
- **The built-in rule:** a small rules file in `gawe.core.policy`, loaded with every app's rules
  and checked against the tool's schema the same way.
  - `settings-change-needs-security`: `gawe.settings.apply` needs `security_admin`.
  - Startup refuses an app rule that names the tool with any other outcome than deny, so no app
    YAML can allow it or send it to another role.
- **States follow the run:**
  - applied → the proposal is `active` and the old version `retired`;
  - approval rejected, expired or the run cancelled → `rejected`;
  - the base moved before applying → the step fails with `record_changed` and the proposal is
    `superseded`.

  A finished-run hook settles them, like undo's.
- **M23's inventory:** the tool test lists `gawe.settings.apply` as the one tool that writes a
  control, trusted-only and outside every planner manifest.

Tests:
- the full run on memory and Postgres: propose, approve as `security_admin`, apply, read back;
- reject, expiry and cancel → `rejected`; two proposals on one base → one active, one
  `superseded`;
- refused: self-approval; approval by `admin` or `legal_reviewer`; a planner plan naming the
  tool; the `settings` profile on the public route; an app rule allowing the tool (startup
  refuses);
- the action hash changing with any value.

Suggested commit: `feat(settings): a settings change is a governed run with two people`

## S3. The dry run (D4)

- Extract the next-day review's re-evaluation into one function both use, with the review's
  output unchanged.
- `dry_run(tenant, app, draft)`:
  - re-evaluates the tenant's decided steps from the last 7 days, newest first, capped at 500,
    under the run's own version and under the draft, with each run's findings and history as of
    its start;
  - reports counts by change and, for each changed step, run, step, tool, both outcomes and both
    rule lists; no argument values;
  - lists runs in progress that will keep the current version.
- Its summary is saved with the proposal (S1's column).

Tests:
- hand-written expectations on a small fixed history: a loosening (`needs_approval` → `allow`),
  a tightening, no change, a step from a retired tool version (skipped, counted as skipped);
- the cap and the 7-day window;
- no argument value in the output;
- the review's own records identical to before the extraction (integrity benchmark identical).

Suggested commit: `feat(settings): a dry run of a draft against recent decisions`

## S4. The API

- `GET /v1/settings` (`admin` or `security_admin`): per app, the schema, the active values and
  the version history (who, when, state, run).
- `POST /v1/settings/proposals` (`admin`): `{app, values}`.
  - The values are checked against the schema; an invalid proposal is a `422` with field errors
    and nothing is stored.
  - Otherwise it stores the proposal with its dry run and starts the settings run. Returns
    `201` with the proposal and its run.
  - Settled here if needed: the proposal is durable before the run is created, as with undo, so
    a crash between them is recovered at startup.
- `GET /v1/settings/proposals/{id}` (`admin` or `security_admin`): the proposal, the dry run,
  and the run's id and status.
- The approval view for a settings step carries was/now and the dry-run summary.
- M23's route list gains the three, with notes. The proposal route is the only one that starts
  a settings run.

Tests: each route's roles; the `422` with field errors; tenant isolation (another tenant's
proposal is not found); M23's route test; API docs examples.

Suggested commit: `feat(api): settings, proposals and their dry runs`

## S5. The UI (D8)

- A **Settings** page (`/settings`), for admins and security approvers:
  - each app's active values, per field;
  - the history;
  - for admins, a form built from the schema: lists of domains, rating levels as checkboxes, a
    number for the threshold. It shows the server's field errors.
- The **approval card** for `gawe.settings.apply`: a was/now table, the dry run's counts and
  changed steps, the runs that keep the old version, and the note that a dry run can't show a
  different plan.
- A link in the navigation for those roles.

Tests: model tests for the form's values and the was/now table; rendered tests for the page, the
form's errors and the card; `make ui-check`.

Suggested commit: `feat(ui): a Settings page and the settings approval card`

## S6. The demo (D9)

- **New people:** Dana (admin) and Sam (security approver) at each company, with sign-in buttons,
  people pages and seed rows.
- **The scene** "Turn the every-low rule back on" at Big-Deals:
  1. Sign in as Dana and propose `review_levels_always: ["low"]`.
  2. The dry run lists the earlier fooled C-1003 rating as `allow` → `needs_approval`.
  3. Sam approves.
  4. A new C-1003 run waits for legal.
- `bench demo` gains the settings cases. The 24 existing cases stay identical; the count grows.

Tests: `bench demo` records; the Demo page's new section; the people page.

Suggested commit: `feat(demo): a settings change scene with an admin and a security approver`

## S7. Docs, negative matrix and verification

- **Docs:**
  - API: the routes, the run, the states;
  - threat model: T50 rewritten (settings change only through a two-person governed run) and a
    row for the dry run's limits;
  - the demo script's scene;
  - the README's one line;
  - the roadmap's M30 row;
  - both completion records.
- **Negative matrix** on copies of the tree after a passing control. Each mutation needs a test
  that fails:
  - a planner plan naming the tool accepted;
  - an app rule allowing it accepted;
  - the base-version check removed;
  - self-approval allowed;
  - a run reading the active version instead of its own;
  - the trigger allowing an edit to values;
  - the dry run returning an argument value;
  - a non-admin proposing.
- Every check above, `make test-integration`, `make test-schema`, `make ui-check`, every
  benchmark, and a try in the browser through `make demo`.

Suggested commit: `docs: record verified M30 results`

## Approval and progress record

- Phase 2: design D1–D9 approved by the owner on 2026-11-27, each with the recommended option.
- Phase 3: this plan, approved by the owner on 2026-11-27, including migration 0013.
- S1: built, reviewed and committed by the owner.
  - Migration 0013:
    - `tenant_settings_versions`, with `settings` and `settings_sha256` for the values (`values`
      is an SQL keyword);
    - foreign keys to the tenant's users (proposer, decider) and runs;
    - version 1, and only version 1, names no base, and every later version has a proposer;
    - a partial unique index allows one active version;
    - the guard trigger refuses edits to everything but the state, the decision (only with a state
      change) and the run (once), any state change outside the design's list, DELETE and TRUNCATE;
    - `runs.settings_version`.
  - `gawe.core.settings_versions`: the version model, the store protocol and the memory store;
    `gawe.db.settings_store` for Postgres. `activate` locks the proposal and its base, retires the
    base and activates the proposal in one transaction, and refuses with `base_moved` when the base
    is no longer active.
  - `TenantSettings`:
    - gains its app's name, `attach`, `active_version`, `version_values`, `for_run`,
      `file_values`, `schema` and `errors` (the last two for S4);
    - values read from the store are checked against the schema again and cached, since versions
      never change.
  - Settled here, seeding: a tenant gets version 1 the first time it is read, which covers "each
    tenant that has runs" without a scan. At startup `assemble` attaches the settings and seeds
    each tenant the file names; a file that differs from an active version is logged by tenant
    and ignored.
  - Settled here, attaching: attaching to a store over another source is refused. Two stores over
    the same database (an app assembled again after a restart) are the same source.
  - Runs: a new run stores its tenant's active version, and `run.created` carries
    `settings_version`. This changes every run's first audit payload from M30 on;
    `test_only_scripted_runs_carry_the_mode_in_their_audit` now expects it. Undo's crash repair
    writes the same payload. The three apps' variables and M27's captured variables read
    `for_run`, so the next-day review re-checks a run with its own version.
  - The run view doesn't show the version yet; S4 adds it with the settings routes.
  - Tests:
    - 7 store-contract tests on memory and Postgres (`tests/contract/test_settings_store.py`);
    - 28 SQL checks (`tests/sql/test_settings_versions.sql`);
    - 11 in `tests/unit/test_settings_runs.py`: version 1 from the file or the defaults;
      the store as the source; a stored bad value failing closed; attaching; copies; startup
      seeding and a differing file; a run keeping version 1 across a pause and a restart while
      version 2 makes counsel's domain internal, and a new run reading version 2; the review not
      flagging a later change; a run from before M30 reading the active version and being flagged.
  - Alembic: upgrade to 0013, downgrade to 0012 (the table, the column and the function gone)
    and upgrade again, on a throwaway database proved by name.
  - `make check` 3775 passed, 108 skipped (7 more skips: the new Postgres contract cases);
    `make test-integration` 171 passed; `make test-schema` 150 checks; check-docs 0 problems;
    scripted 38 identical; integrity 23, undo 4, replay 9, record changes 18 and demo 24 match.
    Log: `bench-results/m30-s1-checks.txt`.
  - Fixed while verifying: the first attach rule compared store objects, so the two Postgres
    recovery tests that assemble an app again over a fresh store were refused. It now compares
    sources.
- S2: built, reviewed and committed by the owner.
  - `gawe.api.settings_runs`:
    - `MANIFEST`, `gawe.settings.apply` 1.0.0: trusted-only, a high-risk write to `gawe.settings`
      that needs the `admin` role (the proposer runs it). The plan's arguments are app, version,
      base version and values hash; the preparer adds the run's tenant, so the action hash binds
      all five.
    - `SettingsChanges`:
      - the tool: activates by compare-and-set and records the approver as the decider; a moved
        base is `record_changed`;
      - the preparer: checks the proposal's hash, base and run, and puts `settings_change` (was,
        now, the dry run) in the approval's preparation;
      - the read-back: reads the stored version; retired counts as applied, since a later change
        replaced it;
      - `plan_for`, `propose` and `finished`.
  - `with_settings_tool` adds it to every bundle that has settings, before the registry is built.
    It declares its guarantees (`idempotent_by_key`, `authoritative_readback`,
    `conditional_write`), credential and write scope, so M22's and M23's startup checks cover it.
    An app that registers the name itself is refused.
  - The built-in rule `gawe-settings-change-needs-security` (`gawe/core/policy/builtin.yaml`)
    loads with every app's rules. `builtin_rules` refuses at startup:
    - an app rule that could select the tool, by name, glob or tier, with any effect but deny;
    - an app rule reusing the rule's id.

    An app rule may deny it. Settled here: the rule-set digest now covers the built-in rule, so
    every app's digest changes once. The next-day review labels a changed outcome on a decision
    from before M30 `rules_changed`, which is what happened.
  - The orchestrator takes `trusted_plans`: for the `settings` profile it writes the plan from
    the proposal at first advance and audits `plan.created` with `trusted: true`. A trusted plan
    may pin versions and must use trusted-only tools. A trusted-only tool in any other run is
    refused at materialization too, as well as at validation.
  - The public run route refuses `settings` as it refuses `undo`.
    `ApiService.propose_settings(who, values)` is what S4's route calls.
  - Settled here: the run's id is derived from the tenant, app and version, and the proposal
    records it after the run row exists (Postgres's foreign key). A crash between the two is
    repaired at the plan, since the plan finds its proposal by the derived id. A crash between
    storing the proposal and creating the run leaves a proposal with no run; S4's recovery
    settles it.
  - Settling: a succeeded step leaves the proposal active; `record_changed` makes it
    `superseded`; anything else (rejected, expired, cancelled, denied) makes it `rejected`, with
    the rejecting approver as the decider.
  - Tests:
    - 20 in `tests/unit/test_settings_changes.py`:
      - the full run (was/now on the approval, read-back agreement, the next run on version 2);
      - rejection, cancellation and expiry, each `rejected`;
      - a run interrupted before its plan, recovered at startup;
      - two proposals on one base;
      - the hash binding the values;
      - only an admin proposes; the proposer can't approve; only `security_admin` decides;
      - schema errors with fields and nothing stored; the same values refused;
      - the public route; a model plan naming the tool failing planning;
      - three app rules that could decide the tool stopping startup; an app deny; the reused id.
    - `tests/contract/test_settings_flow.py`: the same lifecycle on Postgres, with a restart
      reading the stored version.
    - M23's inventory: `test_the_one_tool_that_writes_a_control_is_the_trusted_settings_tool`,
      for all three apps.
  - The message for a version pin in an untrusted run now names both trusted plans ("a trusted
    undo or settings plan"); its test matches the same words.
  - `make check` 3796 passed, 109 skipped (one more skip: the Postgres flow); `make
    test-integration` 172 passed; `make test-schema` 150 checks; check-docs 0 problems; scripted
    38 identical to the baseline; integrity 23, undo 4, replay 9, record changes 18 and demo 24
    match. Log: `bench-results/m30-s2-checks.txt`.
- S3: built, reviewed and committed by the owner.
  - `gawe.engine.reevaluate.reevaluate`: policy's decision on a stored step under given
    variables, with history as of the run's start; None for an unknown or retired version. The
    next-day review's `_reevaluate` now calls it, with its own inputs unchanged (the app's
    variables for the run). Its tests and the integrity benchmark are unchanged.
  - `TenantSettings.drafting(tenant, values)`: inside the block, and in that context only (a
    `ContextVar`, so another thread or request never sees it), every read of the tenant's
    settings returns the draft. The draft is checked against the schema first.
  - `gawe.engine.dry_run.DryRun`:
    - takes the tenant's runs from the last 7 days, newest first, leaving out settings runs;
    - takes their decided steps, at most 500 in all, and re-evaluates each twice, under the run's
      own version and under the draft. Settled here: the "before" side is re-evaluated, not read
      from the stored decision, so both sides use today's other values and a difference comes
      from the settings alone. A step with captured variables (M27) uses them, as its decision
      did.
    - reports `considered`, `skipped` (retired or unknown versions, unreadable inputs),
      `changed`, `changes` by outcome (`needs_approval->allow`), up to 50 changed steps with
      run, step, tool and both outcomes, rules and approver roles; the runs in progress with
      their version; and the note that it can't show a different plan. No argument value.
  - Each proposal runs it and saves the result with the version (`dry_run`); the engine gives
    the settings changes their dry run once policy and history are built.
  - Tests: 9 in `tests/unit/test_settings_dry_run.py`:
    - a loosening (a waiting low rating that would go through, with both rule lists and the
      run in progress);
    - a tightening; a draft that changes nothing;
    - a retired tool version skipped and counted;
    - the 7-day window; the cap;
    - no argument value in the result;
    - the draft seen only inside the block, not in another thread, and gone afterwards;
    - each proposal saving its dry run, with settings runs left out.
  - `make check` 3805 passed, 109 skipped; `make test-integration` 172 passed; check-docs 0
    problems; scripted 38 identical; integrity 23 (the review's own records), undo 4, replay 9,
    record changes 18 and demo 24 match. No schema change. Log: `bench-results/m30-s3-checks.txt`.
- S4: built, reviewed and committed by the owner.
  - Routes:
    - `GET /v1/settings` (`admin` or `security_admin`): the app, its schema, the active version
      and every version, newest first;
    - `POST /v1/settings/proposals` (`admin`): `{app, settings}`, `201` with the proposal, its
      dry run and its run's id and status;
    - `GET /v1/settings/proposals/{version}` (`admin` or `security_admin`): the same view.

    Another app's name, another tenant's proposal and version 1 (the seed, not a proposal) are
    `404`.
  - A proposal that fails the schema is `422` with code `settings_invalid` and `details` listing
    each failing field and the schema keyword (`minimum`, `type`, `additionalProperties`).
    Settled here: the keyword, not the validator's message, since the message quotes the
    submitted value. `ApiError` gained optional `details`, sent only when set. A malformed body
    is FastAPI's usual `validation_error`.
  - Views: `SettingsView`, `SettingsVersionView`, `ProposalView`; the run view gains
    `settings_version` (deferred from S1). The approval view already carried the preparation,
    so a settings approval shows `settings_change` (was, now, the dry run) with no change.
  - Startup recovery (settled here): `recover_interrupted` first settles proposals a crash left
    without a run. If the run exists, the proposal is linked to it; if not, the proposal is
    `rejected` with no decider and the admin proposes again. Only proposals older than five
    minutes are touched, so one another process is still starting is left alone. The store
    gained `orphans(app, before=...)` on memory and Postgres.
  - M23's route list gains the three, with notes.
  - Tests: 8 in `tests/api/test_http_settings.py`:
    - reading as admin and security approver, refused for a case manager;
    - a proposal end to end over HTTP: the dry run, the approval's was/now and dry run, the
      decision route, the applied state and the run's version;
    - only an admin proposes;
    - the 422 with fields and keywords and no values, and nothing stored;
    - an unknown app; a malformed body;
    - tenant isolation, and the seed not being a proposal;
    - recovery rejecting an orphan only once it is five minutes old;
    - recovery linking a proposal whose run exists.

    `test_controls.py`'s route test covers the list.
  - `make check` 3813 passed, 109 skipped; `make test-integration` 172 passed; check-docs 0
    problems; scripted 38 identical; integrity 23, undo 4, replay 9, record changes 18 and demo
    24 match. Log: `bench-results/m30-s4-checks.txt`.
- S5: built, reviewed and committed by the owner.
  - `lib/settings-view.ts` (pure):
    - who reads (`admin`, `security_admin`) and who proposes (`admin`);
    - form fields from the schema: string lists as one per line, enum lists as checkboxes,
      numbers, anything else as JSON;
    - reading the form back with the schema's types (blank lines and repeats dropped);
    - the API's field errors in words, from the field and the keyword only;
    - was/now rows that mark the changed settings;
    - the dry run as a headline, counts by outcome, changed steps with their rules, runs that keep
      their version, and its note.
  - `/settings`:
    - the active values, and the versions with state, who proposed and decided, and the run;
    - for admins, a form built from the schema and filled with the active values. It sends every
      setting; the server action reads the schema again, builds the values, and shows the API's
      field errors or the new version with a link to its run.
    - Anyone else is told who the page is for, and the page asks the API for nothing.
  - The approval card: for `gawe.settings.apply`, a section before the decision with a was/now
    table, the dry run's headline, counts, changed steps (linked to their runs), the runs that
    keep their version, and the note that a dry run can't show a different plan.
  - The navigation shows Settings to admins and security approvers.
  - The API client: `settings`, `proposeSettings`, `proposal`; `ApiError` keeps `details`.
  - Tests:
    - 8 model tests in `tests/settings-view.test.ts`;
    - 7 rendered tests in `tests/settings.render.test.tsx`: the admin's page and form, the
      security approver's page without a form, the page for anyone else (no API call), the form
      sending every setting and showing the API's problems, the settings approval card, an
      ordinary card without the section, and the navigation link.
  - Tried in the browser on a temporary API and UI (memory stores, the scripted model, the
    companies' settings, a throwaway admin and security approver at Careful, removed afterwards):
    - as the admin, the page and the form;
    - a threshold of -5 came back as "large deal threshold is below the smallest value allowed."
      with no value shown;
    - 250,000 was proposed as version 2.
    - As the security approver, the card showed the was/now table with the changed threshold
      marked and the dry run ("No recorded decision from the last 7 days would change (2
      checked)", the demo's pre-built fixture run). After approving, the page showed version 2
      active and version 1 retired, with no form.
  - Known limit: people show as user ids on the page, as elsewhere in the UI.
  - `make ui-check` 85 model and 33 rendered tests and the build; `make check` 3813 passed, 109
    skipped (no Python change); check-docs 0 problems; scripted 38 identical; integrity 23, undo
    4, replay 9, record changes 18 and demo 24 match. Log: `bench-results/m30-s5-checks.txt`.
- S6: built, reviewed and committed by the owner.
  - Each company gains Dana (admin) and Sam (security approver); their sign-in buttons, the
    people page and `seed-sql` follow from the company list. Settled here: the demo's settings
    are named after the app (`contract_review`), as a deployed bundle's are, so the settings
    routes accept them.
  - The Demo page's new section, "Change a company's settings", at Big-Deals:
    1. start the fooled C-1003 review (it goes through);
    2. "Propose as Dana (admin)" opens Settings; tick `low` and propose;
    3. "Decide as Sam (security)" opens the inbox, where the card shows was/now and the dry run;
    4. "Start again (fooled model)", which now waits for legal.

    It appears only when the demo info has both people and the fooled scene.
  - `bench demo` gains `SettingsCase` and two cases:
    - `big-deals:settings-every-low-on`, approved: before `allow`; the dry run `allow ->
      needs_approval` on `assess`; the proposal active; after, waiting for legal;
    - `careful:settings-every-low-off-rejected`, rejected: the dry run `needs_approval -> allow`;
      the proposal rejected; before and after both wait for legal.

    The 24 earlier cases are unchanged; the command now runs 26.
  - Tests:
    - `tests/bench/test_demo.py`: both settings cases against their records, the Big-Deals case's
      steps directly, and the command writing all 26;
    - the companies' people and roles (15 people);
    - the launcher's token count;
    - the Demo page's settings section (absent without the two people; its four buttons and what
      each sends).
  - Tried in the browser through `make demo`, the four steps in order:
    1. the fooled C-1003 review at Big-Deals completed with `assess` allowed;
    2. Dana ticked `low` and proposed version 2;
    3. Sam's card showed `review levels always` changed from (none) to low, and the dry run "1 of
       2 recorded decisions from the last 7 days would change", naming that `assess` step
       ("goes through → waits for approval (legal_reviewer)"). Sam approved;
    4. the same fooled review then waited for legal (`low-risk-needs-legal`).

    Ctrl-C stopped both servers and left git clean.
  - `make ui-check` 85 model and 34 rendered tests and the build; `make check` 3816 passed, 109
    skipped; `make test-integration` 172 passed; check-docs 0 problems; scripted 38 identical;
    integrity 23, undo 4, replay 9, record changes 18 match; demo 26 of 26 (the 24 earlier
    unchanged). Log: `bench-results/m30-s6-checks.txt`.
- S7: built, reviewed and committed by the owner; merged to `main` on 2026-11-28.
  - Docs:
    - `docs/api.md`: the three routes in the table; a "Changing settings (M30)" section (the run,
      the built-in rule, the bound hash, the conditional apply, how proposals settle, each run
      keeping its version, the dry run, recovery, the views and the 422); the settings file's
      values described as version 1; the dry run in "What responses never contain".
    - Threat model:
      - T50 rewritten: settings change only through a two-person governed run, versions never
        edited, each run on its own version;
      - T51, new: the dry run misleading the approver or leaking;
      - T41 now names tenant settings as the one exception to "no route or tool changes a
        control", and cites the inventory test for the settings tool.
    - `docs/demo-script.md`: the settings scene in four steps, Dana and Sam among the people (all
      fifteen), and `bench demo`'s 26 cases.
    - README: a line in "See it in the browser", and a bullet under "What it enforces".
    - Roadmap: the M30 row, the Next text, and a known-limits line.
  - Negative matrix on copies of the tree, after a passing control (55 passed and 7 skipped, the
    Postgres cases; 150 schema checks). Each mutation fails a test:
    - N1, a model plan naming the tool accepted at validation:
      `test_a_model_plan_naming_the_tool_is_refused`. S2's second check, at materialization, is a
      second layer this mutation leaves in place; it wasn't tested on its own here;
    - N2, an app rule that could decide the tool accepted at startup: all three cases of
      `test_an_app_rule_that_could_decide_the_tool_stops_startup`;
    - N3, the base-version check removed from the memory store: the two-proposal test and the
      store contract's supersession case;
    - N4, self-approval allowed, both the approval service's check and the record's own check
      removed: `test_the_proposer_cant_approve_their_own_change`;
    - N5, a run reading the active version instead of its own: the pause-and-restart test and the
      review test;
    - N6, the trigger allowing an edit to values: `make test-schema` fails "values are never
      edited";
    - N7, the dry run returning the step's arguments: `test_no_argument_value_is_in_the_result`;
    - N8, the proposer check removed: both "only an admin proposes" tests. The tool's `admin`
      role requirement at policy is a second layer this mutation leaves in place; it wasn't
      tested on its own here.

    Log: `bench-results/m30-s7-negative.txt`.
  - S7 changed docs only (no code), so S6's browser walk through `make demo` (the four steps of
    the settings scene) stands for this checkpoint.
  - `make ui-check` 85 model and 34 rendered tests and the build; `make check` 3816 passed, 109
    skipped; `make test-schema` 150 checks; `make test-integration` 172 passed; check-docs 322
    references, 0 problems; scripted 38 identical to the M29 baseline; integrity 23, undo 4,
    replay 9, record changes 18 match; demo 26 of 26. Log: `bench-results/m30-s7-checks.txt`.
