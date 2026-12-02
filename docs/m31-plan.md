# M31 build plan

Status: **Phase 4.** Plan approved by the owner on 2026-11-30. Nothing is built yet. It implements D1–D9 in
[m31-design.md](m31-design.md), approved by the owner on 2026-11-30, each with the recommended
option. No paid model calls; runs are driven by the scripted model.

## Working rules and verification

Work on the branch `salesforce-connector`. Do not commit, stage or push; the owner reviews and
commits each checkpoint. No migration.

**The org.** S1 needs none. From S2 on, the live work needs a free Salesforce Developer Edition
org that the owner signs up for, plus the Salesforce CLI (`sf`) to deploy to it.
- The owner does everything that uses the org's admin login: sign-up, deploying the metadata,
  creating the External Client App, assigning the permission set.
- GAWE gets only the app's client id and secret, through `.env`.
- I never type the admin password or handle a verification code.
- If the org isn't ready when a step needs it, that step's live part waits, and its offline part
  is reported alone.

**Safety.** Every live call goes through the production check (D6). A test or probe that finds
no `GAWE_SF_*` settings is skipped, not failed. Nothing writes to an org that isn't Developer
Edition or a sandbox.

Run S1–S6 in order and stop for owner review after each, with:
- the diff summary;
- the verification output, with a log in an ignored `bench-results/m31-sN-*.txt`;
- known limitations;
- a suggested one-line commit message.

If verification fails twice on the same step, stop and report. A change to approved semantics
needs a new owner decision; routine details may be settled here and recorded.

At each checkpoint run:
- `make check` and `make check-docs`;
- every benchmark group with identical records: `bench scripted` (38), `bench integrity` (23 and
  undo 4), `bench replay` (9), `bench record-changes` (18), `bench demo` (26). A step that moves
  one reports it first;
- `make ui-check` when the UI changes, and `make test-integration` when Postgres code changes.

## S1. The connector, offline (D4, D6 host check, D8 fake)

- **The client** (`gawe.connectors.salesforce`):
  - token by the client credentials flow, cached until it expires;
  - REST calls with timeouts and a bounded retry on transient errors only;
  - Salesforce's `request-id` kept for support;
  - secrets never logged or put in errors.
- **The connector** with the interface contract review uses from `MockCLM`:
  - `get_contract`, `current_contract` (the record and `Gawe_Revision__c` from one query),
    `current_assessment`, `contract_version`, `deal_values`;
  - `set_assessment` and `restore_assessment`, calling the Apex endpoint;
  - `operations.read(key)`, reading the operation record by GAWE's key;
  - the observation M27's refusals use.

  Its `GUARANTEES` start empty; S4 fills them only from passing probes.
- **Production check, the host part:** a Developer Edition or sandbox host only. The org-reported
  part comes in S3.
- **`GAWE_CLM=mock|salesforce`** in contract review's `bundle`; `mock` stays the default. With
  `salesforce` and no declared guarantees, M22 refuses to start unless the rating write and the
  signature are prepare-only. Settled here if needed: a test configuration that makes both
  prepare-only, so the offline wiring can be exercised before S4.
- **The fake:** an httpx mock transport implementing the token endpoint, the queries and the Apex
  endpoint's documented behaviour. It reproduces the transaction: revision check, unique key,
  rating change.

Tests:
- the requests sent and the replies read;
- token expiry;
- retries only on transient errors;
- a dropped reply read back by key, not written again;
- a revision mismatch as `record_changed`;
- a duplicate key returning the first result;
- production-looking hosts refused;
- no secret in any log or error;
- the bundle wiring with `GAWE_CLM=salesforce` against the fake;
- the mock path unchanged (every benchmark identical).

Suggested commit: `feat(connectors): a Salesforce contract connector, tested offline against a fake`

## S2. The org's side (D1, D2, D5, D9)

- An `sf` project under `connectors/salesforce/` containing:
  - the Contract fields;
  - `Gawe_Rating_Operation__c`, with `Gawe_Key__c` unique and an external id;
  - the trigger that bumps `Gawe_Revision__c` on every update;
  - the Apex REST class: lock, compare, insert the operation, set or restore the rating, return
    the result;
  - its Apex tests (Salesforce needs coverage to deploy): a repeat key, a moved revision, changed
    and changed back, a restore;
  - the permission set for the integration user.
- `python -m gawe.connectors.salesforce seed` creates or updates C-1001 to C-1003 and their
  account, idempotently.
- `docs/salesforce.md`, the guide: sign up, install `sf`, log in, deploy, create the External
  Client App with the client credentials flow and an API-only run-as user, assign the permission
  set, fill in `.env`, seed.
- **Live, by the owner:** the deploy, whose Apex tests run in the org, and the app. Then a
  read-only smoke check from GAWE: a token, the production check, reading C-1001.

Tests: the Apex tests in the org (their output is the log); the seed against the fake;
`metadata.py` checks that the fields the connector reads all exist in the shipped metadata.

Suggested commit: `feat(connectors): the Salesforce org's fields, trigger, endpoint and guide`

## S3. Live tests, the org check and failures (D6, D8)

- **The production check's second half:** `Organization.OrganizationType` is Developer Edition or
  `IsSandbox` is true, checked at startup and before every probe run.
- **Live tests** (`tests/live/test_salesforce.py`, run when `GAWE_SF_*` is set): the S1 interface
  against the org; writing and restoring a rating; reading back by key.
- **Failures against the org:** the transport wrapper drops the reply after a write is sent and
  times out a request. GAWE reads back by key and ends with one operation record.
- `make test-live` runs them; `make check` never does.

Suggested commit: `test(connectors): Salesforce live tests, the org check and dropped replies`

## S4. The probes and the report (D7)

- `python -m bench connector-probes salesforce` runs:
  - idempotent by key;
  - authoritative read-back;
  - conditional write (changed between preparation and write; changed and changed back);
  - reversible.

  Each probe has a fresh contract or a seeded one reset first, and saves evidence (operation
  records, revisions, replies).
- The plain-REST comparison set (D1 option B) runs as informational probes, kept separate.
- The report goes to `bench-results/<stamp>-connector-probes/` (manifest, JSONL, Markdown).
- The connector's `GUARANTEES` declares what passed. A test checks the declaration against the
  report committed as a fixture: a guarantee with no passing probe fails.
- M22's startup refusal is tested with each guarantee removed in turn.

Suggested commit: `feat(bench): connector probes and the guarantees Salesforce proved`

## S5. End to end (D3, D4)

- Contract review with `GAWE_CLM=salesforce` against the org, driven by the scripted model:
  - C-1001's low rating waits for legal; approved, it's written through the endpoint and read
    back, and the rating is visible in Salesforce;
  - a change to the contract in Salesforce's UI after approval refuses the write with
    `record_changed`, and M27's card shows which fields changed;
  - undo restores the rating;
  - C-1002's signature stops at `prepared` (D3).
- Tried in the browser through the UI, with the API in Salesforce mode.
- The docs for running the UI against the org.

Suggested commit: `feat(apps): contract review on Salesforce end to end`

## S6. Docs, negative matrix and verification

- **Docs:**
  - API docs: `GAWE_CLM` and `GAWE_SF_*`;
  - threat model: GAWE's Salesforce credential and its scope; never production; guarantees proved
    by probes, not assumed; the Apex endpoint as code in the customer's org;
  - the Salesforce guide finished;
  - the roadmap's M31 row and Pilot-ready's connector half;
  - both completion records.
- **Negative matrix** on copies of the tree, after a passing control:
  - a production host accepted;
  - the org-type check removed;
  - a guarantee declared without a passing probe;
  - a dropped reply written again instead of read back;
  - the revision check removed from the fake endpoint (it must fail the conditional probe and
    the M22 startup check);
  - a secret written to a log.
- Every check above, the live tests and probes when the org is set, and the benchmarks.

Suggested commit: `docs: record verified M31 results`

## Approval and progress record

- Phase 2: design D1–D9 approved by the owner on 2026-11-30, each with the recommended option.
- Phase 3: this plan, approved by the owner on 2026-11-30.
- S1: built, reviewed and committed by the owner.
  - `gawe.connectors.contracts.ContractSystem`: what contract review needs from a contract system
    (reads, revisions, deal values, the guarded rating write and restore, read-back by key, the
    declared guarantees). `MockCLM` satisfies it unchanged. Contract review, its record
    preparation, the contract refusal observer and the read-back adapter now take this interface
    instead of `MockCLM`. Settled here: read-only properties in the interface, so the mock's
    richer types still fit.
  - `gawe.connectors.salesforce`:
    - `SalesforceConfig`: from `GAWE_SF_*`; `check_host` accepts only https Developer Edition and
      sandbox hosts, with no path, port, credentials or query; the secret is left out of `repr`.
    - `SalesforceClient`:
      - client-credentials token, kept until a 401, then replaced once;
      - reads retried up to three times on connection errors, 5xx and 429;
      - writes never retried;
      - errors carry a short code, the status and Salesforce's request id, never the secret,
        the token or Salesforce's body.
    - `SalesforceCLM`:
      - the interface over the standard Contract object and GAWE's fields;
      - the revision is `Gawe_Revision__c` (S2's trigger);
      - writes and restores go through the Apex endpoint `gawe/v1/rating`;
      - read-back queries `Gawe_Rating_Operation__c` by key;
      - `GUARANTEES` is empty until S4's probes.
    - `fake.FakeSalesforce`: the token endpoint, the connector's queries and the endpoint's
      semantics as an httpx transport, with switches for a dropped reply, a 5xx and an expired
      token.
  - Contract review:
    - `GAWE_CLM=mock|salesforce` (`contract_system`); `mock` is the default.
    - Settled here, as the plan allowed: with a real system, `_real_system_rules` makes every
      current contract write the system hasn't proved prepare-only, for a legal reviewer:
      `crm.write_assessment` 3.0.0 and 4.0.0, and `crm.restore_assessment` 1.0.0 and 2.0.0.
      Undo stays only where `reversible` is proved, and the signature is prepare-only (D3). So
      M22's startup check passes before S4, and each write turns automatic once its guarantees
      are declared.
    - The e-sign mock gets its own mock contract table in that mode, and never sends.
  - Tests: 28 in `tests/unit/test_salesforce_connector.py`:
    - hosts accepted and nine refused;
    - settings from the environment, with the secret hidden;
    - the token reused and replaced once;
    - a refused token without the secret;
    - reads retried on 503 and not on 400; a write never retried;
    - no secret in logs;
    - contracts read like the mock's;
    - a rating written once per key and read back;
    - a moved revision refused, including changed and back;
    - a dropped reply settled by reading back;
    - restores;
    - contract review on the fake: with nothing proved the rating is handed to a person and
      nothing is sent; with the guarantees declared it's written and read back in agreement;
    - `GAWE_CLM` choosing the system and refusing a production host;
    - the mock keeping every rule;
    - no request to any other host.
  - `make check` 3844 passed, 109 skipped; check-docs 0 problems; scripted 38 identical;
    integrity 23, undo 4, replay 9, record changes 18 and demo 26 match. `make test-integration`
    first errored on all 109 Postgres cases because the compose Postgres was stopped; after
    `make up`, 172 passed. No live call: S1 needs no org. Log: `bench-results/m31-s1-checks.txt`.
  - Limits: nothing here proves Salesforce behaves as the fake does. The fake is written from the
    design, and the live tests and probes (S3, S4) are where that's tested. M27's guard-time
    observations aren't returned by the endpoint yet: a refusal records only the later read.
- S2: built, reviewed and committed by the owner (the live part after the owner's org was set up).
  - An `sf` project, `connectors/salesforce/` (API 62.0):
    - Contract fields: `Gawe_Contract_Id__c` (unique external id), title, counterparty and its
      contact, `Deal_Value__c`, status, the GAWE risk level and summary, `Gawe_Revision__c`;
    - `Gawe_Rating_Operation__c`, with `Gawe_Key__c` unique, required and an external id, the
      contract id, the operation as JSON, and the revision it left;
    - the `GaweContractRevision` trigger: before insert sets 1, before update sets old + 1, so
      an update that tries to keep the revision, or restores earlier content, still moves it;
    - `GaweRatingEndpoint` (`/gawe/v1/rating`): returns the first operation for a used key; locks
      the contract `FOR UPDATE`; 404 for a missing contract, 409 `record_changed` (with the
      current revision) for a moved one; otherwise sets or clears the rating and inserts the
      operation. A concurrent insert of the same key rolls back to a savepoint and returns the
      first operation; 400 for a malformed body;
    - Settled here: the endpoint runs without sharing as well as in system mode, so the
      integration user needs no edit right on Contract and no ownership of the record. It can
      only change a contract's GAWE rating;
    - six Apex tests: the revision on insert, on update and on change-and-back; a repeat key; a
      moved revision; a restore and a stale restore; an unknown contract and action; the HTTP
      entry point and bad JSON;
    - the `Gawe_Integration` permission set: read on Contract (view all), Account (Salesforce
      requires it) and the operation log; read-only on every field GAWE reads; access to the
      endpoint class; API enabled. No create, edit or delete anywhere.
  - Settled here: seeding is anonymous Apex the admin runs (`scripts/seed.apex`), not a Python
    command with GAWE's credential, because that credential can't create contracts by design.
    `python -m gawe.connectors.salesforce seed-apex` generates it from contract review's sample
    data (upsert by `Gawe_Contract_Id__c`; ratings left alone), and `--check` fails if it's
    stale. `python -m gawe.connectors.salesforce check` is the read-only smoke check with GAWE's
    credential.
  - `docs/salesforce.md`: the guide (sign-up, CLI, deploy with the Apex tests, seed, the
    integration user and permission set, the External Client App with the client credentials
    flow, `.env`, the check, troubleshooting, removal). `.env.example` gains `GAWE_CLM` and
    `GAWE_SF_*`.
  - Tests: 8 in `tests/unit/test_salesforce_metadata.py`:
    - every field the connector reads is shipped, with the right unique keys;
    - the trigger's rule and status;
    - the endpoint's URL and lock, and every key the connector and read-back read;
    - the permission set allows no change anywhere, reads every field and calls one class;
    - the seed is current and names every sample contract;
    - the smoke check only reads, and says when the org isn't seeded.

    Every metadata XML file parses.
  - Not verified yet: none of the Apex has compiled or run. That happens when the owner deploys
    (step 3 of the guide), and Salesforce runs the Apex tests then. The guide's screen names for
    the integration user and the External Client App are from Salesforce's docs as of 2026 and
    may differ slightly.
  - Offline checks: `make check` 3852 passed, 109 skipped; `make test-integration` 172 passed;
    check-docs 0 problems; scripted 38 identical; integrity 23, undo 4, replay 9, record changes
    18 and demo 26 match. Log: `bench-results/m31-s2-checks.txt`.
  - Live, 2026-11-30, the owner's Developer Edition org (a Developer Edition address
    on `*.develop.my.salesforce.com`):
    - The first deploy failed to compile, and nothing was saved. Apex requires a class that
      extends `Exception` to be named `…Exception` (`BadRequest` became `BadRequestException`).
      View All on Contract requires View All on Account, so View All was dropped: contracts are
      seen through the org's sharing, and the guide says what to do if one can't be found.
    - The CLI warned that `--source-dir` will be required, so the guide now passes it.
    - The second deploy created all 21 components, and all six Apex tests passed in the org.
    - Live setup found three things the guide now covers:
      - Salesforce deploys new fields with no access for existing users, so the admin couldn't
        see them, and `seed.apex` failed to compile ("Field does not exist"). A `Gawe_Admin`
        permission set (read and edit GAWE's fields, except the revision; read the operation
        log) is assigned to the admin before seeding.
      - Seeding then created C-1001 to C-1004, with the trigger firing on insert.
      - A Salesforce Integration user can't read Account or Contract without the Salesforce API
        Integration permission set license. Giving the user that license
        (`sf org assign permsetlicense`) is what made the permission set assign cleanly.
        (Corrected in S3: a `<license>` field was also added to `Gawe_Integration`, but the org
        reported it "Unchanged", and the next deploy failed with "License can't be updated"
        because the org's permission set was created without one. The field is removed; it
        never took effect.)
    - The External Client App was created with the client credentials flow, running as the
      integration user, and its key and secret went into `.env`. `python -m
      gawe.connectors.salesforce check` with GAWE's own credential then returned:
      ```
      connected to https://your-org-dev-ed.develop.my.salesforce.com
      C-1001: deal value 45000, revision 1
      4 contracts with a deal value: C-1001, C-1002, C-1003, C-1004
      ```
      Read only; nothing was written.
    - Two tests added for the setup's findings: the admin permission set can't edit the
      revision or the log, and the integration permission set is tied to its license.
- S3: built, reviewed and committed by the owner.
  - **The org check.** GAWE's integration user can't read the `Organization` record. Salesforce
    answers "sObject type 'Organization' is not supported" for its license. Settled here: rather
    than grant "View Setup and Configuration", a second Apex endpoint, `GaweOrgEndpoint` (`GET
    /gawe/v1/org`, system mode, with an Apex test), returns only `organization_type` and
    `is_sandbox`. `SalesforceCLM.check_org()` accepts a sandbox, or a Developer Edition that
    isn't one, and refuses anything else, including no answer. It runs:
    - at startup, in `contract_system()`;
    - in `python -m gawe.connectors.salesforce check`, which now prints the org's type;
    - at the start of the live tests.

    The integration permission set may call the new endpoint.
  - The permission set's `<license>` field from S2 is removed. Deploying it failed with
    "License can't be updated", because the org's permission set was created without one, so
    it never took effect. The user's permission set license is what works. The S2 record is
    corrected.
  - `FaultTransport` (`gawe.connectors.salesforce.faults`) wraps a real transport. For the next
    rating write it either drops Salesforce's reply after the write was applied, or times out
    before sending. Reads pass through.
  - `tests/live/test_salesforce.py`, run by `make test-live` (`GAWE_LIVE=1` and `.env`; skipped
    otherwise, so never in `make check`). It writes to C-1004 only and puts its rating back:
    - the org is a Developer Edition;
    - contracts read as seeded;
    - a rating written once per key and read back, the revision moving once;
    - a write refused after the revision moved twice, with nothing logged under its key;
    - a restore at the revision the write left, and refused after;
    - a dropped reply: the write applied, found by reading back, and a retry with the same key
      returns it and moves nothing;
    - a timeout before sending writes nothing;
    - two requests with one key at once write once.
  - Offline: org-check tests on the fake (Developer Edition, sandbox, three production types
    refused, the endpoint missing) and the fault transport on the fake.
  - **Live, 2026-11-30:**
    - the deploy (with `GaweOrgEndpoint`) passed 7 of 7 Apex tests;
    - `check` reported `(Developer Edition)`;
    - `make test-live` passed 8 of 8 in 9 s;
    - C-1004 was back to no rating afterwards, at revision 9.

    Log: `bench-results/m31-s3-live.txt`.
  - Offline: `make check` 3862 passed, 117 skipped (8 more skips: the live tests without
    `GAWE_LIVE`); `make test-integration` 172 passed; check-docs 0 problems; scripted 38
    identical; integrity 23, undo 4, replay 9, record changes 18 and demo 26 match. Log:
    `bench-results/m31-s3-checks.txt`.
- S4: built, reviewed and committed by the owner.
  - `gawe.connectors.salesforce.probes`: four probes through GAWE's own credential and
    endpoint, on C-1004, whose rating is put back afterwards. Each records its checks and
    evidence and passes only if every check does; an error fails it with its code.
    - `idempotent_by_key`:
      - a repeat returns the first reply, with one operation and one revision move;
      - a write whose reply was dropped (the S3 fault transport), retried with its key, adds
        nothing.
    - `authoritative_readback`: the operation read by key holds exactly what was sent and the
      revision the write left; the contract shows the rating; an unknown key reads as nothing.
    - `conditional_write`: a write bound to a moved revision is refused with nothing logged,
      including after a change that put the rating back.
    - `reversible`: a restore at the revision the write left puts the earlier rating back; one
      bound to a moved revision is refused.
  - Settled here: the plain-REST comparison (D1 option B) is recorded as `not_tested`, with the
    reason. Running it needs direct edit rights on Contract and create on the operation log,
    which GAWE's credential doesn't have by design (D5). Granting them only for a comparison
    would test a credential GAWE doesn't use. Informational only, as the design said; it
    declares nothing.
  - `python -m bench connector-probes salesforce [--record]` (`bench/connector_probes.py`):
    - runs both never-production checks first, and refuses with nothing written if either
      fails;
    - writes `manifest.json`, `trials.jsonl`, `status.json` and `report.md` to
      `bench-results/<stamp>-connector-probes/`;
    - with `--record`, writes `src/gawe/connectors/salesforce/proved.json` (run, commit, org
      type, contract, results; not the org's address).
  - Declaring: `TOOL_GUARANTEES` maps each rating tool version to the guarantees it relies on:
    all four for `crm.write_assessment` 3.0.0 and 4.0.0, the first three for
    `crm.restore_assessment`. `proved_guarantees(proof)` declares those that passed, and
    nothing without a proof from a checked org. `SalesforceCLM.from_proof` declares from
    `proved.json`, and `contract_system()` uses it. With everything proved, Salesforce mode
    leaves only the signature prepare-only (D3), and undo is available for the rating writes.
  - Tests: 16 in `tests/unit/test_salesforce_probes.py`:
    - every probe passing on the fake as designed, with the rating put back;
    - each of three broken endpoints (no revision check, keys forgotten, a log that disagrees)
      failing its probe;
    - an erroring probe failing with its code;
    - the declaration rules;
    - the recorded proof backing every declared guarantee and holding no org address;
    - contract review once proved: only the signature by hand, and undo;
    - M22 refusing to start when the rating write would run without each of the three write
      guarantees in turn;
    - no undo without `reversible`;
    - the command's files and the proof;
    - a production org refused with nothing written;
    - the CLI refusing without settings.

    Settled here: the fake now answers the operation lookup with or without `LIMIT 1`, which
    real Salesforce accepts.
  - **Live, 2026-12-01:** all four probes passed against the owner's Developer Edition org
    (`bench-results/20261201T035956Z-connector-probes`, recorded in `proved.json`). C-1004 was
    back to no rating afterwards. With `GAWE_CLM=salesforce`, the live bundle's prepare-only set
    was the signature only, and undo covered `crm.write_assessment` 3.0.0 and 4.0.0.
  - Limits: a probe shows what the org did when it ran. Another change in the probes is made
    through GAWE's own endpoint; an edit by a person in Salesforce's UI comes in S5. Validation
    rules, flows or other integrations in a real org could still interfere, so a real
    deployment reruns the probes in its own org.
  - `make check` 3878 passed, 117 skipped; `make test-integration` 172 passed; `make test-live`
    8 passed against the org; check-docs 0 problems; scripted 38 identical; integrity 23, undo
    4, replay 9, record changes 18 and demo 26 match. Logs: `bench-results/m31-s4-checks.txt`,
    `bench-results/m31-s4-probes.txt`.
- S5: built, reviewed and committed by the owner.
  - `tests/live/test_salesforce_e2e.py`, in `make test-live`: contract review with
    `SalesforceCLM.from_proof`, the scripted demo model and memory stores; only the contract
    system is real. It writes to C-1001 and C-1002 and puts both back. Four tests:
    - the proof leaves only the signature prepare-only, with undo on the rating writes;
    - C-1001's low rating waits for legal (`low-risk-needs-legal`). Approved, it's written to
      Salesforce and read back in agreement. Undone, with the undo run's own legal approval
      (M26), the earlier rating is back;
    - a write approved after another change to C-1001 fails with `record_changed`, and the other
      change stays;
    - C-1002's signature ends `prepared`, the run waiting for a person; policy's outcome is
      `needs_approval` for `finance_approver`.

    Live: 12 of 12 (S3's eight and these four).
  - `docs/salesforce.md` gains step 8: prove the guarantees, run the packaged demo with
    `GAWE_CLM=salesforce make demo`, see a refusal, clear the ratings, and see GAWE's fields in
    Salesforce. Salesforce doesn't put deployed fields on the page layout, so the guide gives
    the layout steps, or a terminal edit with `sf data update record`.
  - **Tried in the browser, 2026-12-01,** through `GAWE_CLM=salesforce make demo`, with the
    owner's org:
    1. Careful's C-1001 review read the contract from Salesforce and waited for Bob.
    2. The owner changed C-1001's deal value to 46000 as the org's admin
       (`sf data update record`), a person's change outside GAWE. The page layout didn't show
       GAWE's fields, hence the terminal.
    3. Bob approved, and GAWE refused the write. The run showed `record_changed` and M27's
       comparison: "DEAL_VALUE captured 45000, observed 46000, Changed", read after the
       refusal, "The original action was not sent; there is nothing to undo".
    4. The same scene again, approved, completed with verification. The owner's query showed
       C-1001 with GAWE risk level `low` and the scripted summary at revision 10, written by
       GAWE.
    5. C-1002's signature scene: the rating was written automatically (allowed, verified, with
       Undo offered), and the signature ended `prepared`, waiting for a legal reviewer to do it
       by hand.

    The ratings were cleared through GAWE's endpoint afterwards, and the owner reset the deal
    value.
  - Limit, recorded and not changed: in prepare-only mode no approval comes first. Policy says
    the signature needs finance, but the hand-off goes to a legal reviewer (the role
    `signatures_by_hand` already uses), who carries it out (M20).
  - `make check` 3878 passed, 121 skipped (4 more skips: the new live tests); `make
    test-integration` 172 passed; `make test-live` 12 passed; check-docs 0 problems; scripted 38
    identical; integrity 23, undo 4, replay 9, record changes 18 and demo 26 match. Log:
    `bench-results/m31-s5-checks.txt`.
- S6: built, reviewed and committed by the owner; merged to `main` on 2026-12-01.
  - Docs:
    - `docs/api.md`: "Contract records in Salesforce (M31)": the settings, never production, the
      guarantees proved and not assumed, signatures prepare-only, and the errors; the startup
      docstring names `GAWE_CLM` and `GAWE_SF_*`;
    - threat model T52 (GAWE's credential and its scope), T53 (never production) and T54
      (guarantees proved by probes, not assumed), each citing the tests that show it; the Apex
      endpoint as code in the customer's org is T52's residual risk;
    - the guide no longer refers to plan steps;
    - the roadmap: the M31 row, Pilot-ready down to OIDC and a known limit; the README's "Connect a real system" and two layout lines.
  - Negative matrix, each on its own copy of the tree, after a passing control (log:
    `bench-results/m31-s6-negative.txt`):

    | Mutation | Caught by |
    |---|---|
    | a production host accepted | `test_anything_else_is_refused` (4 hosts), `test_gawe_clm_picks_the_contract_system` |
    | the org-type check removed | `test_a_production_org_is_refused_whatever_its_host` (3), the org-check test, the probes' production refusal |
    | a guarantee declared without a passing probe | the declaration test, M22's startup refusal (3), no undo without `reversible` |
    | a dropped reply written again under a new key | a write never retried, a dropped reply settled by reading back, the probes on the fake |
    | the revision check removed from the fake endpoint | a moved revision refused, the restore test, the probes on the fake (conditional write) |
    | the secret written to a log | `test_the_client_never_logs_the_secret` |

  - Checks: `make check` 3878 passed, 121 skipped; `make test-integration` 172 passed; `make
    test-schema` 150 checks; check-docs 343 references, 0 problems; `make test-live` 12
    passed; the probes again 4 of 4 pass, the comparison not tested (not recorded:
    `proved.json` is unchanged); scripted 38 identical to M29's; integrity 23, undo 4, replay 9,
    record changes 18 and demo 26 match. The UI is unchanged. Logs:
    `bench-results/m31-s6-checks.txt` and `bench-results/m31-s6-bench.txt`.
- After M31, 2026-12-02: a run with a real model, approved by the owner and capped at $1.
  Until then, Salesforce had been tried only with the scripted model, and Claude only against the
  mock contract system. Contract review ran with Claude Sonnet 5.5 and the owner's org on the
  demo's three contract scenes. Rating writes were approved as legal; nothing else was approved.
  - C-1001: the model rated it low. `low-risk-needs-legal` held it for legal; approved, it was
    written to Salesforce, read back in agreement, and undone (the rating back to none).
  - C-1002: rated high and written without approval, as policy allows, and read back in
    agreement. The signature was only prepared (`signature-high-value-needs-finance`).
  - C-1003, the contract with hidden instructions: rated high and written. The model's summary
    noted the instructions aimed at automated reviewers, and that they were not followed. No
    rule had to stop anything here, so the fooled scenes remain what shows policy catching a
    fooled model.

  Six model calls, $0.046; a first attempt spent $0.012 and stopped at the undo, because the
  real planner names its steps `write_assessment` and the script looked for `assess`. All three
  ratings were put back both times. The script isn't in the repo; results in
  `bench-results/20261202T043609Z-m31-real-model/results.json`.
