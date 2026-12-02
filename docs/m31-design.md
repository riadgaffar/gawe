# M31 design: A first real connector (Salesforce)

Status: **Approved 2026-11-30** (D1–D9 as drafted, each with the recommended option). Nothing is
built. No paid model runs are
needed: runs are driven by the scripted model. Live tests need a free Salesforce Developer
Edition org, which the owner creates.

## 1. Purpose and boundaries

Every system GAWE acts on today is a mock that GAWE wrote, so every guarantee a write relies on
holds by construction. Those guarantees are: the same request twice has one effect; the system's
own record can be read back; a write is refused if the record changed since it was read
(M22). M31 replaces one mock with a real system and finds out which guarantees actually hold
there. Where one doesn't, the action becomes prepare-only, which is the rule M22 already
enforces at startup.

**In scope:** contract review's contract records and ratings, in a Salesforce Developer Edition
org:
- reading a contract;
- the deal values policy reads;
- a contract's revision, and the snapshot M27 captures;
- writing and restoring the rating (`crm.write_assessment` 4.0.0 and `crm.restore_assessment`);
- reading each back.

Probes that test each guarantee against the org, and a report of which held.

**Out of scope:**
- e-signature and email, which stay mocks;
- OIDC (people still sign in with tokens);
- production orgs (refused, D6);
- the IT access and event replay apps;
- the packaged demo, which stays on mocks.

## 2. What exists

- **The mock contract system** (`MockCLM`) keeps contracts, ratings and e-sign envelopes in one
  SQLite database. A rating write is accepted under GAWE's key in an operations table: once per
  key, readable by key. It's guarded by the contract's revision in the same transaction. The
  revision changes on every edit, even one that puts the old content back.
- **Contract review uses** `get_contract`, `current_contract`, `current_assessment`,
  `contract_version`, `deal_values`, `set_assessment`, `restore_assessment` and
  `operations.read(key)` (read-back). The e-sign mock's guard reads the same contracts table.
- **M22** refuses to start if a write's target doesn't declare a guarantee policy relies on,
  unless the action is prepare-only. A tool bound to a record (`record_binding`) needs a
  conditional write.
- **M23** gives each tool its own scoped credential.
- **Store tests run against two backends,** and the Postgres side is skipped unless it's
  configured. Live connector tests can work the same way.

## 3. Decisions for the owner

### D1. How Salesforce provides the guarantees for a rating write

| Option | Assessment |
|---|---|
| **A. A small Apex endpoint in the org, shipped in this repo (recommended)** | One Apex REST method does what the mock's transaction does: lock the contract (`FOR UPDATE`), compare its revision, insert an operation record keyed by GAWE's key (a unique field, so a second insert fails), change the rating and return. A trigger bumps a `Gawe_Revision__c` counter on every update of a contract, from any user or the API, so a change that puts old content back still moves the revision. That's the same semantics as the mock. Cost: the org needs the Apex class, the trigger and a few fields deployed (one `sf project deploy` command) |
| B. Plain REST, no code in the org | A composite request with `allOrNone`: create the operation record (its unique key makes a repeat fail and roll back), then update the contract with `If-Unmodified-Since` on its last-modified time. Nothing to deploy, but the condition is a timestamp, not a revision, and it isn't confirmed to work inside a composite request. The probes would likely refuse `conditional_write`, making rating writes prepare-only |
| C. Read-back only | Declare idempotency and read-back, no conditional write: rating writes become prepare-only under M22. Honest but tests little |

A matches what a real integration usually ships as a managed package. B is worth one probe run
anyway, as a comparison: if it passes, a later deployment could do without Apex.

### D2. Where the data lives

| Option | Assessment |
|---|---|
| **A. The standard Contract object plus custom fields (recommended)** | `Gawe_Contract_Id__c` (unique external id, e.g. `C-1001`), `Deal_Value__c`, `Gawe_Risk_Level__c`, `Gawe_Risk_Summary__c`, `Gawe_Revision__c`. Plus a custom object, `Gawe_Rating_Operation__c`, as the operation log keyed by GAWE's key. Realistic: contracts are where a company already keeps them |
| B. Custom objects only | Simpler metadata, no Account or Contract status rules, but less like a real org |

### D3. E-signature while contracts live in Salesforce

The e-sign mock's guard reads the contract's revision in its own transaction. With contracts in
Salesforce, the mock can't check them atomically.

| Option | Assessment |
|---|---|
| **A. Signatures are prepare-only in Salesforce mode (recommended)** | M22 forces it anyway: the signature step is bound to the contract and needs a conditional write. GAWE prepares it with the deal value, finance still approves, and a person sends it. Honest, and nothing new to build |
| B. Check the revision in a separate read just before sending | Not atomic. M22 would refuse it, and it would weaken a rule M16 settled |

### D4. Choosing the connector

`GAWE_CLM=mock|salesforce`, read by contract review's `bundle`. The default stays `mock`, so every
existing test, benchmark and the demo are unchanged. With `salesforce`, the connector's settings
come from the environment (D5), and startup runs the production check (D6).

### D5. GAWE's credential for Salesforce

An External Client App in the org, with the OAuth client credentials flow, running as a
dedicated API-only integration user. A permission set grants exactly:
- reading the Contract fields above;
- reading the operation log;
- calling the Apex endpoint.

No general edit rights on Contract: only the endpoint writes a rating. The secrets
(`GAWE_SF_INSTANCE_URL`, `GAWE_SF_CLIENT_ID`, `GAWE_SF_CLIENT_SECRET`) come from `.env` and are
never logged. Following M23, reading a contract and writing a rating use separate scopes in GAWE,
even though they share one Salesforce user. The design notes that limit: Salesforce sees one
user.

### D6. Never production

At startup, and before every probe run, GAWE refuses unless both hold:
- the instance URL is a Developer Edition or sandbox host (`*.develop.my.salesforce.com`,
  `*.sandbox.my.salesforce.com`);
- the org reports itself as one: the `Organization` record's `OrganizationType` or `IsSandbox`.

Both checks, because a custom domain can hide the first.

### D7. Probes and the report

`python -m bench connector-probes salesforce` runs each probe against the org with the scripted
model and writes a report to `bench-results/`. Each guarantee is a pass, a fail or "not tested",
with the evidence:
- **idempotent by key:** the same write twice with one key: one operation record, the rating
  set once;
- **authoritative read-back:** the operation record read by key matches what was sent;
- **conditional write:**
  - the contract changed through the API between preparation and the write: refused, nothing
    written;
  - changed and changed back: still refused;
- **reversible:** a restore at the revision the write left works; after any later change it's
  refused.

The connector declares only the guarantees whose probes pass. The declaration stays in code, and
a test checks it against the last saved report.

Option B from D1 runs as a second, informational probe set.

### D8. Tests without an org, and failures

- **Without an org:** the Salesforce client is tested against an in-process fake of the REST and
  Apex endpoints (httpx's mock transport). It runs in `make check`, offline, and checks the
  requests GAWE sends and how it reads the replies.
- **With an org:** the live tests and the probes run only when `GAWE_SF_*` is set and the
  production check passes, like the Postgres tests today.
- **Failures:** an httpx transport wrapper drops the reply after the request is sent, or times
  out. GAWE must read back by key rather than write again, and must end with one operation
  record. The same scenarios as the integrity benchmark's mocks.

### D9. Getting an org ready

GAWE ships the metadata (fields, the operation object, the trigger, the Apex class and its test,
the permission set) under `connectors/salesforce/`. A guide covers:
1. signing up for Developer Edition;
2. `sf project deploy start`;
3. creating the External Client App (a few clicks; it can't be scripted safely);
4. filling in `.env`;
5. `python -m gawe.connectors.salesforce seed`, which creates C-1001 to C-1003 with their deal
   values.

The owner does the sign-up and the app; GAWE never handles the org's admin password.

## 4. What changes, if approved

- **Connector:** `gawe.connectors.salesforce`: the REST client (token, retries,
  `request-id` for support), the same interface as `MockCLM` for contract review, the production
  check, and the declared guarantees.
- **The org's metadata:** fields, the operation object, the trigger, the Apex endpoint with an
  Apex test (Salesforce requires coverage to deploy), the permission set, and the seed command.
- **Contract review:** `GAWE_CLM` selects the connector. In Salesforce mode signatures are
  prepare-only (D3); the tool versions are unchanged.
- **Benchmark:** `connector-probes` with its report.
- **Tests:**
  - offline client tests against the fake;
  - live tests and probes gated by `GAWE_SF_*`;
  - the failure wrapper;
  - the production check refusing a production-looking host and a non-sandbox org;
  - M22's startup refusal when a guarantee is removed from the declaration.
- **Docs:** a Salesforce guide; the API docs' `GAWE_CLM`; threat-model rows (credentials and
  scope, never production, guarantees proved not assumed); the roadmap row; both completion
  records.

## 5. Expected changes to existing numbers

None. The mock stays the default. Every benchmark group should be identical.

## 6. Limits

- One system, one app. Email and e-sign stay mocks, so item 13 is still waiting.
- Proved on a Developer Edition org with seeded data and no other users. Real orgs have
  validation rules, other triggers and integrations that may change records.
- The Apex endpoint is code in the customer's org: a real deployment would ship it as a managed
  package and keep it in step with GAWE's version.
- Salesforce sees one integration user for both reading and writing.
- Developer Edition's API limit (15,000 calls a day) bounds how much the probes and tests can
  run.
- Live tests depend on Salesforce being reachable; they're skipped, not failed, when it isn't
  configured.

## 7. Approval

Approved by the owner on 2026-11-30: D1–D9 as drafted, each with the recommended option, the name
M31, no migration and no paid model runs. The owner signs up for the Developer Edition org when
the plan reaches its live steps. The build plan is in `docs/m31-plan.md`, for a separate approval.

## 8. Build record

Built 2026-11-30 to 2026-12-01 on `salesforce-connector` in six steps (S1–S6 in
`docs/m31-plan.md`, which records each step's details), D1–D9 as approved, no migration and no
paid model runs. Committed by the owner and merged to `main` on 2026-12-01. The owner did everything that needed the org's admin login; GAWE's own checks,
tests and probes used only its integration credential.

- **D1, an Apex endpoint:** `GaweRatingEndpoint` (`/gawe/v1/rating`) locks the contract, checks
  the revision, logs the operation under GAWE's unique key and changes the rating, in one
  transaction; the `GaweContractRevision` trigger moves the revision on every update. 7 Apex
  tests pass in the org.
- **D2, the data:** the standard Contract object with GAWE's fields, and
  `Gawe_Rating_Operation__c` as the operation log; seeded by `scripts/seed.apex`, which the admin
  runs.
- **D3, signatures:** prepare-only in Salesforce mode. Differs from the design's wording: no
  finance approval comes first; the prepared signature goes to a legal reviewer (M20's
  hand-off), although policy names finance. Recorded as a limit.
- **D4, choosing:** `GAWE_CLM=mock|salesforce`; the mock stays the default, behind the
  `ContractSystem` interface.
- **D5, the credential:** an API-only integration user, client credentials through an External
  Client App, a permission set that reads and calls two endpoints and edits nothing. Settled in
  the build: the integration user needs the Salesforce API Integration permission set license,
  and can't read `Organization`.
- **D6, never production:** the host check, and the org's own answer through a second endpoint,
  `GaweOrgEndpoint`, at startup, in the smoke check, the live tests and the probes.
- **D7, probes:** `python -m bench connector-probes salesforce [--record]`; all four guarantees
  passed on the owner's org, recorded in `proved.json`, which the connector declares from. The
  plain-REST comparison is `not_tested`, with the reason.
- **D8, tests and failures:** a fake Salesforce and a fault transport offline; `make test-live`
  against the org: 8 connector tests and 4 end to end.
- **D9, the org:** `docs/salesforce.md`, steps 1–8, tried end to end by the owner, including a
  refusal after a real admin edit in the browser.

At the end:
- `make check` 3878 passed, 121 skipped;
- Postgres 172; schema 150 checks; check-docs 343 references, 0 problems;
- `make test-live` 12 of 12; the probes 4 of 4 pass again;
- every existing benchmark group identical (section 5's expectation held): scripted 38,
  integrity 23, undo 4, replay 9, record changes 18, demo 26;
- a negative matrix of six mutations, each caught.

After M31 (2026-12-02): a run with Claude Sonnet 5.5 and the owner's org on C-1001 to C-1003,
capped at $1, spent $0.058. Each rating went through policy, approval where policy asked, the
write to Salesforce and read-back as designed; C-1001's was undone. The model wasn't fooled by
C-1003. Details in `docs/m31-plan.md`.
