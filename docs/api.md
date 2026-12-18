# GAWE HTTP API (v1)

Base path `/v1`. JSON in, JSON out. Interactive docs are served by FastAPI at `/docs` when the
server runs. Every endpoint except `/healthz`, `/v1/demo` and the sign-in routes needs
`Authorization: Bearer <token>`.

## Authentication

One mode per deployment, set by `GAWE_AUTH`. The rest of the API only ever sees an `Identity`:
tenant, user, roles, and whether the caller is a person or a service.

**Token mode** (`GAWE_AUTH=tokens`, the default) is for development and the demo only. Tokens are
random secrets issued out of band. The server stores only their SHA-256 hashes in the file named
by `GAWE_API_TOKENS_FILE`; each hash maps to a tenant, a user and roles. `make dev-tokens` creates
tokens for the people in `scripts/seed_dev.sql`. Tokens don't expire and can't be revoked except
by editing the file and restarting.

**OIDC mode** (`GAWE_AUTH=oidc`, M32) signs people in through an OpenID Connect provider. It needs
`GAWE_STORE=postgres` and `GAWE_OIDC_PROVIDERS`, the provider file. Setup, providers and the
machine-token profiles are in [oidc.md](oidc.md).

- **People** sign in through the UI. The API runs the authorization code flow with PKCE (S256),
  checks the ID token, and returns a GAWE session token (`gs_` and 43 characters). The UI keeps
  it in an HttpOnly cookie and sends it as the Bearer token. The database stores only its
  SHA-256 hash.
- **Sessions** last `GAWE_SESSION_SECONDS` (default 3600) from sign-in, and end after
  `GAWE_SESSION_IDLE_SECONDS` (default 1800) without a request. The idle limit can end a session
  up to a minute early. Sign-out and `python -m gawe.admin disable` end sessions at once.
- **Who may sign in:** only people an operator invited (`python -m gawe.admin invite`). The first
  sign-in links the provider's user to the invite by verified email, once; later sign-ins find
  the person by the provider's issuer and subject. Roles come from the database.
- **Scripts** send the provider's client-credentials access token as the Bearer token. It is
  checked against the provider's keys under the provider's machine-token profile, and accepted
  only for a service registered with `python -m gawe.admin add-service` with that subject and
  client. It works until its `exp`.
- **Services** may call only the routes in the table below marked *service*. Every other route
  answers a service with `403`. A service sees only runs it started: another's run is a `404`,
  its run list holds only its own, and holding `admin` gives it no override.

| Method and path | Purpose |
|---|---|
| `GET /v1/auth/providers` | the providers to offer, `[{name, display_name, signout_url}]`; `signout_url` is the provider's own sign-out page (its `end_session_endpoint` with `client_id`), or `null` if it publishes none, or one that isn't https (or http to this machine); `404` in token mode, which is how the UI tells the modes apart |
| `POST /v1/auth/oidc/start` | `{provider}`; returns `{authorization_url, state, expires_at}`. The request is stored for ten minutes, bound to that provider; `404` for an unknown provider |
| `POST /v1/auth/oidc/finish` | `{provider, code, state, iss?}` from the provider's redirect; returns `{session_token, expires_at}`. Any refusal is `401 sign_in_refused`, with the reason only in the server's log. When the provider signed the person in but GAWE refused them, and the provider file sets `refused_return_uri`, the error also carries `signout_url`: the provider's sign-out address for that person, which the UI sends the browser to ([oidc.md](oidc.md#refused-sign-ins)). The request is used once, `iss` is checked (RFC 9207), and failures count toward the failed sign-in limit |
| `POST /v1/auth/signout` | ends the session in the Bearer header; always `204`. It doesn't sign the person out of their provider; the UI then links to the provider's `signout_url` |

An open event stream checks its caller every 5 seconds. It ends with `event: end` and
`{"status": "signed_out"}` within 6 seconds of sign-out or `disable`, and before the next event
once the session or a script's token has expired. A check that fails, errors or takes longer
than 2 seconds also ends it.

## Errors

Every error is `{"error": {"code": "...", "message": "..."}}`.

| Status | code | When |
|---|---|---|
| 401 | `unauthorized` | missing or invalid token, or an ended session (`WWW-Authenticate: Bearer`) |
| 401 | `sign_in_refused` | an OIDC sign-in could not finish (OIDC mode) |
| 403 | `forbidden` | right tenant, wrong role or not the owner; refused self-approval; a service on a route not open to services |
| 404 | `not_found` | no such run or approval, **or it belongs to another tenant** |
| 409 | `conflict` | approval already decided or expired, action hash mismatch, run busy |
| 429 | `too_many_requests` | too many failed sign-ins from this address; `Retry-After` says how long (default: 20 failures in 5 minutes). Also two files already being read when a run starts from a contract's file (`Retry-After: 5`, see [Contract documents](#contract-documents-from-the-contract-system-m37)) |
| 413 | `payload_too_large` | body over the size cap (default 1.5 MB) |
| 422 | `validation_error` / `bad_request` | malformed body (details list field and reason, never the values) |

## Endpoints

| Method and path | Who | Purpose |
|---|---|---|
| `GET /healthz` | anyone | liveness |
| `GET /v1/auth/providers`, `POST /v1/auth/oidc/start`, `/finish`, `POST /v1/auth/signout` | anyone, OIDC mode only | sign-in, see [Authentication](#authentication) |
| `GET /v1/demo` | anyone, demo mode only | the packaged demo's companies, people and scenes; `404` unless the API runs the scripted demo model. See [The scripted demo model](#the-scripted-demo-model-m29) |
| `GET /v1/me` | any user, *service* | the caller's `user_id`, `tenant_id` and `roles` (used by the UI to check a token), and their `name` and `email` when GAWE knows them, else `null`; see [People and names](#people-and-names-m36) |
| `GET /v1/people?id=…` | any user (not a *service*) | the people and scripts behind up to 100 user ids in the caller's tenant, for display; see [People and names](#people-and-names-m36) |
| `GET /v1/tools` | any user, *service* | registered tools with input schemas |
| `GET /v1/profiles` | any user | the profiles a run may be started with here, sorted; the UI offers only samples for these |
| `GET /v1/profile-inputs` | any user | how each of those profiles takes its document: `{"contract_review": "upload" \| "source", ...}` |
| `GET /v1/settings` | `admin`, `security_admin` | the app's settings and their versions, see [Changing settings](#changing-settings-m30) |
| `POST /v1/settings/proposals` | `admin` | propose new settings: starts a settings run a `security_admin` decides |
| `GET /v1/settings/proposals/{version}` | `admin`, `security_admin` | a proposal and its dry run |
| `GET /v1/people/members` | `admin`, `security_admin`, OIDC mode only | the tenant's people with status and roles, see [Changing people](#changing-people-m33) |
| `POST /v1/people/changes` | `admin`, OIDC mode only | invite someone or change a person's roles or status: `201` with the change, its preview and the run a `security_admin` decides, or `202` when it applied at once |
| `GET /v1/people/changes?subject=&state=&limit=` | `admin`, `security_admin`, OIDC mode only | the recorded changes, newest first |
| `GET /v1/people/changes/{id}` | `admin`, `security_admin`, OIDC mode only | one change |
| `POST /v1/runs` | any user, *service* | start a run: `{objective, profile, document?, source_id?, model_mode?}`. Returns `201` with the new run; planning and execution continue in the background. See [Runs started from a record](#runs-started-from-a-record) |
| `GET /v1/runs?limit=` | any user, *service* | the tenant's runs, newest first; for a service, only the runs it started |
| `GET /v1/runs/{id}` | any user in tenant, *service* (its own runs) | run, steps, policy outcome and evaluated checks per step, each write step's verification record, the conditions it is only checked against (`checked_not_enforced`, see [What targets guarantee](#what-targets-guarantee)), and who decided its approval, when and why (`decision`, see [Decisions and reasons](#decisions-and-reasons-m34)) |
| `GET /v1/runs/{id}/verification` | any user in tenant | independent read-back records for the run, see [Independent write verification](#independent-write-verification) |
| `GET /v1/runs/{id}/steps/{step_id}/trace` | any user in tenant | one step's records joined by hash and key, with any broken link named, see [Tracing a step](#tracing-a-step) |
| `GET /v1/runs/{id}/steps/{step_id}/undo` | any user in tenant | captured undo record and later direct output consumers; see [Undoing a rating](#undoing-a-rating) |
| `POST /v1/runs/{id}/steps/{step_id}/undo` | `case_manager` in tenant | request a separate, policy-checked reversal run; `201` with its run view |
| `POST /v1/runs/{id}/cancel` | starter or `admin`, *service* (its own runs) | cancel: stops the run at the next admission and reports each step (`cancel`, see [Cancels and voided approvals](#cancels-and-voided-approvals-m39)) |
| `POST /v1/runs/{id}/resume` | starter or `admin` | drive the run again, e.g. after a restart; `202` |
| `GET /v1/runs/{id}/audit` | any user in tenant | audit events (type, actor, payload hash, chain hash) |
| `GET /v1/runs/{id}/audit/verify` | any user in tenant | recompute the hash chain and check it against its anchor, see below |
| `GET /v1/runs/{id}/events` | any user in tenant, *service* (its own runs) | server-sent events, see below |
| `GET /v1/approvals` | approver | open approvals this caller could decide now |
| `POST /v1/approvals/{id}/decision` | approver | `{decision: "approved"\|"rejected", action_hash, comment?}`; returns the approval with its `comment`. The comment is the approver's reason: everyone who can read the run sees it, see [Decisions and reasons](#decisions-and-reasons-m34) |
| `GET /v1/handoffs` | the role the setting names, not the requester | prepared actions this caller could mark now, see [Hand-offs](#hand-offs) |
| `POST /v1/handoffs/{run_id}/{step_id}` | the same | `{outcome: "done"\|"not_done", action_hash, reference?}`, once |
| `GET /v1/review-items?status=` | `legal_reviewer` | next-day review items in the tenant; `status` is `open` (default), `confirmed`, `missed_risk` or `all` |
| `POST /v1/review-items/{id}/verdict` | `legal_reviewer` who did not start the run | `{verdict: "confirmed"\|"missed_risk"}`, once; a second verdict is a `409` |

## The scripted demo model (M29)

`GAWE_LLM_PROVIDER` picks the model: `anthropic` (the default; needs `ANTHROPIC_API_KEY` and
`GAWE_LLM_MODEL`) or `demo`, the packaged demo's scripted model, which needs no key. `make demo`
sets it; see [docs/demo-script.md](demo-script.md#the-packaged-demo).

- **It answers only the demo's documents.** Each scene's objective and document are fixed; the
  model finds its script by the objective's hash and refuses a run whose document does not match
  it. It cannot answer anything else.
- **`model_mode`** on `POST /v1/runs` is `honest` or `fooled` and picks which script answers.
  It is accepted only under the demo model: under `anthropic`, sending it at all is a
  `422 bad_request`, as is any other value. The run view and the approval view carry the run's
  `model_mode` (`null` for every run under a real model), and the UI labels such runs "Scripted
  demo model" on the run, its approval card and its audit trail.
- **`GET /v1/demo`** needs no token and returns the companies (key, name, tenant id, people with
  their roles), the scenes (objective, document, modes, what to expect) and, on memory stores,
  `fixture: {company, run_id}`, the pre-built run whose audit trail was altered. It never returns
  a token. Outside demo mode it is a `404`.
- **Sign-in tokens** are written by the launcher (`python -m gawe.demo run`) into
  `.demo-data/demo/tokens/`, fresh each start: the API's token file (hashes only) and the UI
  server's sign-in file. The API never writes either. The UI's one-click sign-in reads the second
  only with `GAWE_UI_DEMO=1`, only while `GET /v1/demo` answers, and only for a request whose
  host is this machine.

## Per-company settings (M29)

`GAWE_TENANT_SETTINGS` names a JSON file, read once at startup, that sets an app's settings per
tenant:

```json
{"tenants": {"<tenant id>": {"review_levels_always": [], "large_deal_threshold": 250000}}}
```

Each tenant's values are checked against the app's schema and merged over its defaults; a
tenant not in the file gets the defaults, and with no file every tenant does. An unknown key, a
wrong type or an empty list where one is required stops startup. Contract review's settings are
`review_levels_always` (default `["low"]`, the ratings that always need legal),
`large_deal_threshold` (100,000), `internal_domains` and `blocked_domains`.

Since M30 the file's values (or the defaults) are each tenant's **version 1**. After that the
stored versions are the source: a file that later differs from a tenant's active version is
logged at startup and ignored. A change is a new version, made as below.

## Changing settings (M30)

A settings change is a governed run, not an edit:

1. An `admin` proposes new values for an app (`POST /v1/settings/proposals`). They are checked
   against the app's schema; values that fail are a `422` and nothing is stored.
2. GAWE stores the proposal as the next version, naming the active version it replaces, saves a
   dry run with it (below), and starts a run with the `settings` profile. The server writes that
   run's plan: one step, `gawe.settings.apply`, a trusted-only tool no model plan can name. The
   public run route refuses the `settings` profile.
3. The step goes through policy. The engine's own rule, `gawe-settings-change-needs-security`,
   sends it to a `security_admin`. No app's rules can allow it or send it to another role:
   startup refuses an app rule that could select the tool with any effect but deny. As with
   every approval, the person who proposed can't decide. The approval binds the action hash,
   which covers the app, the version, the version it replaces, the values' hash and the tenant.
   Its preparation, `settings_change`, holds the old values (`was`), the new ones (`now`) and
   the dry run.
4. Approved, the step activates the version only if the version it replaces is still active
   (a conditional write); otherwise it fails as `record_changed`. A read-back checks the stored
   version.
5. When the run ends, the proposal is settled: `active` if applied (the old version becomes
   `retired`), `superseded` if another change was applied first, `rejected` if it was rejected,
   expired, cancelled or denied.

**Each run keeps its version.** A run records its tenant's active settings version when it
starts (`settings_version` on the run view and in its `run.created` event), and every decision in
it, after a pause, a restart or in the next-day review, reads that version. A change applies to
runs started afterwards. A run from before M30 has no version and reads the active one.

**The dry run.** When a proposal is made, GAWE re-checks the tenant's decided steps from the last
7 days (newest first, at most 500), twice: under each run's own version and under the proposed
values, with each run's findings and history as of its start. It reports how many were checked,
skipped (a retired tool version, or inputs no longer readable) and changed; changes counted by
outcome (`needs_approval->allow`); up to 50 changed steps with their run, step, tool and both
outcomes, rules and approver roles; and the runs in progress, which keep their version. It
never returns an argument value. It can't show a different plan: a model might have planned
differently under other settings, and steps that never reached policy aren't counted.

**Recovery.** A proposal a crash left without its run is linked to its run if the run exists,
and otherwise rejected, at startup; only proposals more than five minutes old are touched.

| Route | Who | Returns |
|---|---|---|
| `GET /v1/settings` | `admin`, `security_admin` | `{app, schema, active, versions}`: the schema a proposal must fit, the active version, every version newest first |
| `POST /v1/settings/proposals` | `admin` | `{app, settings}` (every setting) → `201` `{proposal, dry_run, run_id, run_status}` |
| `GET /v1/settings/proposals/{version}` | `admin`, `security_admin` | the same view; `404` for another tenant's, for version 1 (the seed), or a version that doesn't exist |

A version is `{app, version, state, settings, settings_sha256, base_version, proposed_by,
decided_by, run_id, created_at, decided_at}`. Another app's name is a `404`.

A proposal that fails the schema is a `422` with code `settings_invalid` and `details`, one per
failing field: `{"field": "large_deal_threshold", "problem": "minimum"}`. The problem is the
schema keyword (`minimum`, `type`, `additionalProperties`...), never the submitted value.

## Contract records in Salesforce (M31)

`GAWE_CLM` chooses contract review's contract system: `mock` (the default) or `salesforce`.
With `salesforce`:
- GAWE reads contracts, deal values and each contract's revision from a Salesforce org;
- it writes and restores ratings through GAWE's Apex endpoint in that org;
- it reads each write back from the org's own log, by GAWE's key.

The routes and views are unchanged.

**Settings:** `GAWE_SF_INSTANCE_URL`, `GAWE_SF_CLIENT_ID`, `GAWE_SF_CLIENT_SECRET` (an External
Client App with the client credentials flow, running as an API-only integration user), and
optionally `GAWE_SF_API_VERSION` (default `v62.0`). [salesforce.md](salesforce.md) sets them up.

**Never production.** Startup refuses unless both hold:
- the instance is an https `*.develop.my.salesforce.com` or `*.sandbox.my.salesforce.com` host;
- the org itself, asked through GAWE's read-only `gawe/v1/org` endpoint, reports a Developer
  Edition or a sandbox.

**Guarantees are proved, not assumed.** The connector declares only the guarantees (see [What
targets guarantee](#what-targets-guarantee)) that the last recorded probe run passed in the org
(`python -m bench connector-probes salesforce --record`, kept in
`src/gawe/connectors/salesforce/proved.json`). A contract write without the guarantees it relies
on is prepare-only, handed to a legal reviewer, and undo is offered only where `reversible`
passed. With every probe passed, ratings run as on the mock.

**Signatures are prepare-only** in this mode. The e-sign mock can't check a Salesforce
contract's revision in its own transaction, so GAWE prepares the envelope and a person sends it.

**Errors from Salesforce** surface as a step's error code, never with Salesforce's message, the
token or the secret:
- `record_changed`: the contract moved since the approval was bound; refused, nothing written;
- `contract_not_found`;
- `salesforce_<code>`: refused for another reason before anything was written.

When Salesforce can't be reached, or answers a write with an error after possibly accepting it,
the step is read back by its key, as for any write.

## Runs started from a record

A profile can read its document from a record in another system instead of an upload. IT Access
reads from the ticket system; contract review, since M37, can read the contract's own file (see
[Contract documents](#contract-documents-from-the-contract-system-m37)):

- `source_id` is required, and `document` is refused. The id is at most 64 characters of
  letters, digits, `.`, `_` and `-`.
- The server fetches the ticket's text in the caller's tenant. An unknown ticket, another
  tenant's ticket or an unreadable ticket system is a `422` with its code, and no run is created.
- A profile without a source refuses `source_id`.
- The run keeps `source_id` (also in `GET /v1/runs/{id}` and in the `run.created` audit event).
  The fetched text is cleared when the run ends, as an upload is.

Policy reads who filed the ticket and through which channel from the ticket system, not from its
text. Grant preparation reads the ticket again and refuses one that is no longer open
(`ticket_not_open`).

An approval appears in the inbox only for someone holding the role the policy named, who did not
request it, in the same tenant, while its step is still waiting. The approver sees the tool, the
exact resolved arguments and the `action_hash`, and must send that hash back; a different hash is a
`409`.

The approval view also splits the arguments the way the tool declares them:

- `typed_fields`: recipients, amounts, ids, levels, record versions and end dates, as path and
  value, in the tool's order.
- `free_text_fields`: text the model wrote, each with its path, the label "Written by the model
  from an untrusted document", its length in code points, and the text in a separate `content`
  field. The UI shows content only after an explicit expand.
- `difference`: the comparison with the most recently approved call of the same tool in the same
  tenant. Typed fields are listed as added, removed or changed with their values; free text only
  as changed or unchanged. `previous_approval_id` is null when there is no earlier approved call.
- `history`: for a tool whose app declares history (M24), the earlier actions on the same
  subject that the step's rules counted, oldest first, at most the latest 10: `tool`, `run_id`,
  `step_id`, `run_started_at` and `values`, the typed arguments the app names (in Contract
  Review, the earlier `risk_level`; in IT access, the earlier grant's `system` and `level`).
  Empty for other tools. The `history.read` audit event counts all of them, by reference only.

Values a tool does not declare are listed as free text. `resolved_args` stays in the view for
clients that need the raw arguments.

## Contract documents from the contract system (M37)

Contract review reads an uploaded document by default. With `GAWE_CONTRACT_DOCUMENTS=source`
(the mock), or always with `GAWE_CLM=salesforce`, it reads the contract's own file from the
contract system instead, and the rating is bound to that file.

**Starting a run.** `POST /v1/runs` with `profile: "contract_review"` and `source_id: "C-1001"`, the
contract id; `document` is refused. `GET /v1/profile-inputs` says which way each profile takes
its document; the UI shows a contract id field instead of the file picker when it's `source`.
In Salesforce mode `GAWE_CONTRACT_DOCUMENTS=upload` refuses to start.

**Which file.** In Salesforce, the file the contract names in `Gawe_Document_Id__c`, which must be
linked to it, at its latest version. A contract with files but none named is refused, even with
one file. The mock picks the named file, or the only one. GAWE reads PDF with a text layer,
`.docx`, plain text and Markdown; the type comes from the bytes, and the system's label must
agree.

**A refused start** creates no run. Each refusal is a `422 bad_request` whose message ends with
its code; nothing from the file, its name or its text is in it:

| Code | Why |
|---|---|
| `document_not_found` | the contract has no file |
| `document_ambiguous` | several files and none named (the mock) |
| `document_not_named` | files are linked but none is named (Salesforce) |
| `document_not_linked` | the named file isn't linked to the contract, or GAWE's user can't see it |
| `document_too_large` | over 10 MB, a `.docx` over 50 MB unpacked or 2,000 parts, or a PDF over 500 pages |
| `document_too_long` | the text is over 200,000 characters; it's never cut short |
| `document_type_mismatch` | the bytes aren't the type the label says, or not a type GAWE reads |
| `document_encrypted` | an encrypted PDF |
| `document_has_no_text` | no text layer (a scan) |
| `document_has_images` | images cover over a quarter of a page, or of the page size for a group of Word images with no text between them |
| `document_text_too_sparse` | a PDF averaging under 500 characters a page (text drawn as outlines, for one) |
| `document_timeout` | extraction took over 30 seconds |
| `document_unreadable` | malformed or hostile, or the extraction process died |
| `source_not_found` | no such contract |
| `source_unavailable` | the contract system failed or couldn't be reached |

`extraction_busy` is the `429` above: two files are already being read in this process. A third
start is refused at once, not queued.

**What the run keeps.** `source_id`, and `source_version` in `GET /v1/runs/{id}`: the system,
`document_id`, `version_id`, the file's `sha256` and `byte_size`, `file_type`, `pages`, and the
marks `hidden_chars` (characters a person can't see when they open the file; exact for Word,
approximate for PDF, as `hidden_exact` says) and `tracked_changes` (unaccepted changes in a Word
file, read as if accepted). Ids, a hash, counts and flags; never text. An uploaded run's
`source_version` is `null`. The text the Reader sees includes hidden text, so the run view shows
both marks to the approver.

**After the approval.** Preparation checks the contract's revision, then chooses the file again
and refuses the step with `document_changed` if it's another file or version. In Salesforce every
file change moves the revision (new version, link, unlink, delete, the named field), so a change
after preparation fails the write with `record_changed`. A step whose tool takes a contract id is
refused with `wrong_contract` if the id isn't the run's own, after `$ref` resolution, before
preparation.

**Record evidence** for such a refusal (the step's `record_evidence`, see [Captured record
fields](#captured-record-fields-and-refusal-comparisons-m27)) gains `document`:
`state` (`changed`, `unchanged` or `unavailable`), the `run_document_id` and `run_version_id` the
run read, the `current_document_id` and `current_version_id` the contract pointed at when the
refusal was observed, `reason` (a refusal code, when the current file couldn't be chosen) and
`observed_at`. It's read once, after the refusal, by ids only; the file isn't downloaded. `null`
for an uploaded run.

### Coverage

A refused start leaves no run, so GAWE records every start that's about the document in
`document_attempts`: tenant, contract id, `accepted` (with the run) or `refused` (with the code),
who and when. No file content or name. To see what that costs in coverage:

```bash
python -m gawe.admin coverage --tenant <tenant id or name> [--since 2026-12-01]
```

It needs `GAWE_DATABASE_URL` (Postgres) and the same `GAWE_CLM` as the API. `--tenant` is needed
when the database has more than one tenant: the contract inventory isn't divided by tenant. It
writes nothing. For each contract the integration can see (the mock's contracts; in Salesforce,
every Contract with a GAWE id GAWE's user can query) it prints the latest attempt and the latest
confirmed rating, and one status:

- **never tried (API):** no start from the API;
- **unresolved:** the latest attempt was refused and no confirmed rating is newer;
- **accepted, no confirmed rating since:** the file was read, but the run is waiting, was
  rejected or failed, or its write wasn't confirmed;
- **rated:** a confirmed rating at or after the latest attempt.

Then the period's totals: attempts, accepted, refused by code, and the refusal rate. `--since`
limits the totals only; the latest facts are all time, so an old refusal stays unresolved.

How to read it:
- "Rated" means a confirmed write: the step ran and its read-back confirmed what the system
  recorded. An approval, a prepared step or an accepted file doesn't count.
- Left out: contracts GAWE's credential can't see; malformed and unauthenticated starts;
  starts refused as busy, for an unknown contract or during an outage (these count only in the
  `gawe.document.attempts` metric, as `not_counted`); uploads, CLI runs and benchmarks.
- Ratings come from any start path, but attempts only from the API.

### Running extraction

Files are turned into text in a child process, one per file: the bytes on standard input, an
empty environment, no inherited open files, an empty working folder removed afterwards, killed
after 30 seconds. On Linux it also gets 512 MB of address space and 30 s of CPU. At most two run
at a time per GAWE process.

That limits what a hostile file can take: memory, CPU, time. **It isn't a security boundary.** The
child runs as GAWE's operating-system user, so a parser bug that runs code could read what GAWE
can (`.env`, the SQLite stores) and reach the network. Where contract files come from people
outside the company, run extraction where it can't: under its own user with no read access to
GAWE's files, or in a container or sandbox with no network. GAWE doesn't do this for you (threat
T66).

**macOS has no memory or CPU limits**: only the 30-second kill and the two-at-a-time cap hold,
and startup logs a warning. Use it for development. Any other platform without the limits
refuses to start with the source on.

## Undoing a rating

M26 supports a person undoing `crm.write_assessment@3.0.0` in Contract Review. The contract
system holds one current rating and summary. Before dispatch, GAWE saves the prior fields and
bound revision in an undo record. An unreadable current rating fails preparation with
`record_version_unavailable`, before policy or dispatch. The record becomes `armed` only when
independent read-back agrees with the original write and observes its resulting revision. Earlier assessment versions,
email, e-signature, replay and grants are not reversible through this endpoint.

`GET /v1/runs/{id}/steps/{step_id}/undo` returns:

| Field | Meaning |
|---|---|
| `record` | The stored undo record, or `null`: original tenant/run/step, tool/version, action hash and operation key, subject, prior rating and summary (or `null` for no rating), bound and resulting revisions, state, reason, creation time and store revision |
| `later_steps` | Later steps in the original plan whose top-level arguments directly reference this step's output, each with `step_id`, `tool` and `outcome` |
| `notice` | `Effects of later steps stay as they are.` |

This view is available to tenant members and includes the captured prior summary. Its state is
stored evidence, not a live check of the contract's revision. The UI shows the written and prior
ratings as captured values, collapses the model-written summary, and offers Undo to a case
manager only while the matching record is armed and unused. The later-step list is not a
transitive dependency graph or a list of everything people did after reading the rating.

To request undo, POST to the same path with no body. The caller need not have started the original
run, but must be a `case_manager` in its tenant. Trusted code supplies the prior fields and the
original write's resulting revision; no model supplies restore arguments. The response is `201`
with the new run view, which may still be running or waiting for approval. Poll that run by its
returned `run_id` or open it in the UI.

The run has profile `undo` and one trusted-only `crm.restore_assessment@1.0.0` step. Neither Reader
nor Planner is called. Public `POST /v1/runs` refuses profile `undo` with `422 bad_request`; model
plans cannot name the restore tool. The restore goes through normal policy, separation of duties,
execution and read-back. Restoring low or no rating needs legal approval; other rating rules,
including a downgrade relative to counted history, can also require review.

| HTTP status | `error.code` | Refusal before a reversal run starts |
|---|---|---|
| 404 | `not_found` | Run or step missing, or run belongs to another tenant |
| 403 | `forbidden` | Caller lacks `case_manager` |
| 409 | `not_reversible` | Original tool/version has no undo capability |
| 409 | `undo_unavailable` | Missing, unreadable, pending or unavailable undo record; includes an unknown or mismatched original outcome |
| 409 | `already_undone` | Undo already requested, used or failed, or its durable request already exists |
| 409 | `undo_of_undo` | The requested step belongs to an undo run |

These categories are distinct: a restore is classified as `undo_of_undo`, and an already-requested
record as `already_undone`, rather than being caught by an earlier unavailable/non-reversible
check. Repeated requests return `already_undone`; they do not create another reversal.

`record_changed` is a **restore-step failure**, not an endpoint refusal: the target compares the
bound resulting revision inside the restore transaction, and accepts nothing if any change has
occurred since the original write, even a change away and back. Two writes at the same revision
cannot both land. Inspect the undo run's step/error and verification evidence for its outcome.
An uncertain restore is reconciled by its own operation key, never blindly sent again.

Undo states are `pending` before confirmation, `armed` after agreement, `unavailable` when the
original cannot be confirmed, `requested` after a durable request, `used` after confirmed restore,
and `failed` when the reversal run ends unsuccessfully. The key derives deterministically from
the original operation key using domain `gawe.undo.v1`. A durable `undo_request` job repairs a
crash between the request and run creation and completes the linking bookkeeping. The original
run gets `step.undo_requested`, then `step.undone` or `step.undo_failed`; each links both runs,
steps and action hashes. The undo run has its own audit chain. Later effects stay: undo does not
recall an email, signature, or decision someone made after seeing the rating.

## Hand-offs

An app can make a tool version prepare-only (`AppBundle.prepare_only`, empty in both shipped
apps). GAWE then resolves, prepares and checks such a step as usual but never sends it: the step
stops at `prepared` and the run at `waiting_for_person`, and a person does it by hand in the target
system.

- `GET /v1/handoffs` lists prepared steps in the caller's tenant whose role the caller holds, on
  runs the caller didn't start. Each has the same `typed_fields` and `free_text_fields` as an
  approval (no `difference`), the `action_hash`, the `role`, the policy outcome and reason, and the
  preparation record.
- `POST /v1/handoffs/{run_id}/{step_id}` records what the person did: `done` (with an optional
  `reference`, up to 120 letters, digits, `.`, `_`, `:` and `-`, such as an envelope id) or
  `not_done`. The `action_hash` must be the one shown. Refusals carry a code as the message:
  `role_required` and `requester_cannot_mark` are `403`; `action_hash_mismatch` and
  `not_waiting_for_a_person` (already marked, cancelled or never prepared) are `409`;
  `reference_invalid` is `422`. Another tenant's run, or a step that was never handed off, is `404`.
- Done counts as success for later steps; not done ends the run as `denied` with
  `handoff_not_done`. Nothing may use a hand-off's output.
- The run view's step carries `handoff`: the role, who marked it, when, and the reference. The
  audit trail records the mark by user with the hash, role and the reference's length, never its
  text.

The engine records the person's word; it can't confirm what they did in the target system.

## Decisions and reasons (M34)

Each step on the run view carries `decision`: who decided its approval, when and why, or `null`.

| Field | What it holds |
|---|---|
| `outcome` | `approved` or `rejected` |
| `decided_by` | the approver's user id, or `gawe.system` when GAWE closed the approval |
| `decided_at` | when |
| `comment` | the approver's reason, as typed (up to 2000 characters), or `null`; always `null` for `gawe.system` |
| `closed_because` | GAWE's reason code for a closure, or `null`; always `null` for a person |

**Which approval counts:** the latest request for the step's current `action_hash`, if decided;
the same rule execution uses. While a newer request is open, `decision` is `null`, even if an
older request for the same action was decided. Approvals for an older snapshot of the step (a
recipient change) and from an older plan never show.

**Who can read it:** everyone who can read the run: every person in the tenant, and a script for
its own runs only. The approval returned by the decision route carries the same `comment`.
Comments recorded before M34 became visible this way too.

**GAWE's closures.** When a run ends with an approval still open, GAWE rejects it as
`gawe.system`, with `closed_because` set to `run_` and the run's final status. The UI shows each
as a closure, never as someone's rejection:

| `closed_because` | Shown as |
|---|---|
| `run_cancelled` | Closed by GAWE: the run was cancelled. |
| `run_failed` | Closed by GAWE: the run failed. |
| `run_denied` | Closed by GAWE: the run was denied by policy. |
| `run_unknown` | Closed by GAWE: the run ended with an unknown result. |
| `run_completed` | Closed by GAWE: the run ended. |
| anything else | Closed by GAWE because the run ended. |

**What reads the reason:** people and scripts, through these views. GAWE does not feed it into the
Reader, the Planner, policy or its history, or any audit payload; scripts that read their runs
decide for themselves what to do with it.

**Integrity:** the audit trail keeps only the comment's hash, in `approval.decided`; a closure's
code is in `approval.closed`. The step trace checks both against the stored text, so a changed
reason shows there as `approval_not_audited`. The run view shows the stored text without
re-checking it.

## Cancels and voided approvals (M39)

**A cancel** is registered at once and stops the run at the next admission: no step starts, no
approval is requested and no attempt begins after it. An invocation already admitted finishes.
The response, and the run view from then on, carry `cancel`:

| Field | What it holds |
|---|---|
| `outcome` | `cancelled` (the run is finished: cancelled, and its required bookkeeping done), `pending` (a step is still running, or the run's bookkeeping isn't done yet; the `run_finish` sweep finishes it), or `already_finished` (the run had ended; nothing registered) |
| `steps` | each step's `state`, below |

| `state` | Meaning |
|---|---|
| `confirmed` | a write sent and read back in agreement |
| `disputed` | a write sent, and the target's evidence disagrees |
| `uncertain` | a write that may have reached the target: not yet read back, or read back unknown |
| `running` | admitted and not yet returned (only in a `pending` snapshot) |
| `completed_read`, `failed_read` | a read that returned, or failed |
| `not_sent` | a write proven never sent |
| `stopped` | never admitted |

The response is a snapshot; the run view updates until every step has a final state.
`uncertain` can be final: a write whose read-back ended unknown stays `uncertain`. Deciding an
approval of a run that has a cancel registered, or has ended, is a `409` with code
`run_finished`.

**A voided approval** no longer authorizes its step. Each step carries `voided_approvals`, oldest
first, and `asking_again`:

| Field | What it holds |
|---|---|
| `decided_by`, `decided_at` | who approved, and when |
| `voided_at` | when GAWE voided it |
| `reason` | `approver_lost`: the approver lost the authority it relied on before the step was sent; `ambiguous_order`: two requests tied, so neither counts |
| `asking_again` (on the step) | `true` while the step waits for the fresh approval a void asked for |

A voided approval never counts as `decision`. The fresh approval is a new request under the
step's next authorization generation, and the send that follows uses that generation's key (see
[Tracing a step](#tracing-a-step)).

## People and names (M36)

Records keep user ids. The UI shows people by name through one lookup:

```
GET /v1/people?id=<user id>&id=<user id>…
```

- **Answer:** `[{user_id, kind, name, email}]`, one entry for each id found, once each, in the
  order asked. `kind` is `person` or `service`. `name` and `email` may be `null`; a service never
  has an email.
- **Who:** any person in the tenant, whatever their roles. A script gets `403`.
- **Boundary:** the caller's tenant. An id from another tenant is left out exactly like an id that
  doesn't exist, so the answer can't tell them apart. Disabled people still come back: their
  decisions still need a label.
- **Limits:** up to 100 ids a request (`422` above that); no ids is `[]`. The UI asks in batches of
  100 at once, and a failed batch leaves its ids shown as ids.
- **`/v1/me`** carries the caller's own `name` and `email` the same way.

**Where names come from.** Under OIDC sign-in, from the `name` claim in the ID token at each
sign-in ([OIDC](oidc.md#names)); before the first sign-in, or when the claim is missing or refused,
from the operator's `--name`. Under token sign-in, from the token file's optional `name` and
`email`. Every name passes one rule on the way in and again on the way out: text only; no control,
format or line-break characters (bidi overrides and zero-width characters included); normalised to
NFC; spaces trimmed and collapsed; 1 to 100 characters. A stored name that breaks it comes back as
`null`.

**What a name on a page means:**
- **It is the person's current name**, not their name when they acted. A renamed approver shows
  under the new name on old decisions. A rename at the provider shows after that person's next
  sign-in.
- **The email is the address the person was invited with.** It isn't a verified, current address
  at their provider, and it can be stale.
- **The user id is the record.** The audit trail, the step trace and every stored decision keep
  it. The audit page shows each actor's id beside the name.

**Names are display only.** Permissions, roles, policy, the models, the audit trail, events and
benchmarks use user ids. No name is written to an audit payload, sent on the event stream, or
passed to a model or to policy. Because a person may be able to set their own name at the
provider, every line that records a decision or a request ("Rejected by …", "Requested by …",
"proposed by …") shows the email, or the user id, beside the name: neither can be chosen in GAWE,
and both are unique in the tenant.

## Changing people (M33)

In OIDC mode a company changes its own people through governed runs, as it changes its settings
(M30). In token mode people come from the tokens file, and every route below answers `404`
`people_need_oidc`. The operator commands ([OIDC](oidc.md#operator-commands)) stay, for first
setup and recovery, and are recorded the same way.

1. An `admin` proposes (`POST /v1/people/changes`):

   | `kind` | Fields | Needs approval |
   |---|---|---|
   | `invite` | `email`, `name?`, `add` | always |
   | `roles` | `user_id`, `add`, `remove` | when it adds a role, even if it also removes |
   | `disable` | `user_id` | never: applies at once |
   | `enable` | `user_id` | always |

   The change is checked against the company as it is now and recorded with the person's
   authorization revision (a new invite records "nobody with this email"). Roles already held
   are dropped from `add` and roles not held from `remove`; a change left with nothing to do is
   refused `no_change` and nothing is recorded.
2. A change that needs approval starts a run with the `people` profile. The server writes its
   one step, `gawe.people.apply`, a trusted-only tool no model plan can name, and the engine's
   rule `gawe-people-change-needs-security` sends it to a `security_admin`; no app's rules can
   loosen it. The approver is never the proposer nor the person being changed: that person
   doesn't see the approval in their inbox, and deciding it is refused `self_approval`. The
   approval's preparation, `people_change`, holds the person's email and name, their roles before
   and after, and who proposed it.
3. The change applies through one database function, `apply_people_change`, which checks
   everything again under a lock on the tenant: the approval (the run's step, the action hash,
   the role, the expiry, the decider unchanged since deciding and still an active
   `security_admin`, used once), the person's revision, the roles, and that the company keeps a
   governing pair afterwards. A refusal changes nothing and is recorded with its code. Removals
   and disabling apply in the request itself; the answer is `202` with no run.
4. Each role is read on every request, so a change counts from the person's next request.
   Disabling ends their sessions.

**The answer** to a proposal is `{change, preview, run}`. `preview` is
`{roles_before, roles_after, added_roles, reads_every_run}`: for each added role, the rules it
approves under (`{rule_id, reason}`), the tools that require it (`requires`) and the prepare-only
tools it marks done (`marks_done`), from the rules and tools loaded now. `reads_every_run` is true
for an invite and an enable: every active person can read every run in the company.

**A change** is `{change_id, kind, subject, email, name, roles_added, roles_removed,
needs_approval, base_revision, proposed_by, source, run_id, approval_id, state, code, created_at,
settled_at}`. `subject` is null for a new invite until it applies; `source` is `api` or
`operator`. States: `proposed`, then one of `applied`, `rejected` (the approval was rejected),
`expired`, `cancelled` (the run was cancelled, or no run was created within five minutes),
`superseded` (the person changed first) or `refused` (`code` says why: the function's refusal, or
`policy_denied`). A settled change never changes.

**A member** is `{user_id, email, name, status, linked, roles, revision}`, newest first; scripts
aren't listed. `status` is `invited`, `active` or `disabled`; `linked` is whether they have signed
in.

**Refusals** carry the code only, never an email or a name. `invite_pending` (an invite for that
email is already open) and `person_changed` are `409`; every other code is `422`:
`unknown_person` (another tenant's person looks the same), `not_a_person`, `self_change`,
`unknown_role` (nothing loaded uses it), `bad_role_name`, `bad_email`, `bad_name`, `bad_request` (a
field that doesn't belong to the kind), `already_linked`, `person_disabled`, `already_active`,
`no_change` and `no_governing_pair`. A body that fails validation is `422` `validation_error`.
Codes the function records on a refused change also include `approval_missing`,
`approval_rejected`, `approval_mismatch`, `approval_expired`, `approval_void`, `approval_reused`
and `self_approval`.

**A governing pair.** Every change keeps an active `admin` and a different active
`security_admin`. One person holding both isn't a pair. A company without a pair can't change
people through the API; an operator sets one up with `--allow-no-governing-pair`.

**The sweep** (`people_changes` jobs) settles what no run drives: it cancels a change whose run
was never created after five minutes, drives a run whose approval expired while it waited (the
change ends `expired`), and settles a change whose run ended but left it open. Its heartbeat's
overdue count is the open changes whose approval expired more than two intervals ago; it stays
at zero while the sweep runs.

**Retries.** There is no request key. A retried proposal is a second proposal: a second invite is
refused `invite_pending`; of two changes to one person, one applies and the other is
`superseded`; after the first applied, a retry that would do nothing is refused `no_change`.

## What targets guarantee

Each app declares, per write tool version, what its target system guarantees, and startup
refuses a write that relies on something its target doesn't (M22):

| Guarantee | Meaning | Which writes need it |
|---|---|---|
| `idempotent_by_key` | The system records an operation once per GAWE's key | Every write |
| `authoritative_readback` | Its own record of the operation can be read by that key; labels or delayed history don't count | Every write |
| `conditional_write` | It checks the bound record's revision in the write's own transaction | A write that binds a record |
| `reversible` | The target can restore captured prior state conditionally on the original write's resulting revision | A tool/version declared in `AppBundle.undoable`; currently the 3.0.0 rating write only |
| `atomic_reservation` | It reserves against a running total in the write's own transaction | A write that a rule judges with a `counter` policy source |

A write that the app makes prepare-only needs none of them; GAWE never sends it.

Some conditions live in another system, so the target can't check them at the write. The IT app's
grants rely on the ticket still being open (`ticket_open`). Such a condition is read on every
attempt, immediately before the tool is called. If it no longer holds, nothing is sent and the
step fails with `condition_changed`; if it can't be read, `condition_unreadable`. Each check is
audited as `condition.checked` with the condition names and `held`, `changed:<name>` or
`unreadable:<name>`, never what was read. A run's steps list these conditions in
`checked_not_enforced`. The window between that read and the write remains: a ticket closed in
it still gets its grant, which then expires as usual.

## Tool credentials and control systems

Each app gives each tool a credential scoped to what the tool does (`tool_scopes`; M23): a read
tool only `<thing>:read` scopes, a write tool the scope of each resource it declares it writes
(`write_scopes`). The target system checks that credential before every operation and refuses
anything outside it with `credential_scope`, before reading or writing. Startup refuses a tool
with no credential, a read tool holding a scope that changes anything, and a write tool whose
credential lacks or exceeds the scopes of its declared writes.

The IT app's `tenant.control_systems` names the systems that hold another app's controls: `crm`,
where contract review's deal values live, and `billing`, which holds event replay's events, daily
total and limit (M25). Write or admin access to one waits for a
`security_admin` (`control-system-change-needs-security`); read access doesn't. A tenant setting
without the list denies every grant.

## Rules on earlier actions

An app can let rules read its own earlier actions on the same subject (`AppBundle.history`;
M24): earlier steps of a tool, any version, in the same tenant, naming the same subject argument,
read from GAWE's step records. Every step past policy counts except denied, rejected and not-done
ones; in the same run only earlier steps of the plan. A rule may use these only to add a review or
a denial: startup refuses a `history.*` variable in an `allow` rule.

- Contract Review keys on `contract_id`. A `risk_level` lower than the contract's standing rating
  (the highest of the last rating that took effect and every counted one after it) waits for a
  `legal_reviewer` (`rating-lowered-needs-legal`). Writes and restores share this history and its
  subject lock (M26). A successful restore becomes a rating in that history; restoring no rating
  clears the standing rating, while later in-flight/unknown ratings still count.
- IT access keys on the grantee's `email`, lower-cased. Tenant settings `automatic_grants` (2) and
  `history_days` (30): once a person has been granted a system `automatic_grants` times, at any
  level, in the `history_days` before the run started, the next grant waits for a
  `security_admin` (`repeated-grant-needs-security`). A missing or unusable setting denies every
  grant.

Each read writes a `history.read` audit event with the step, the tool, the count and each counted
step's run id, step id and action hash, never argument values; history that can't be read records
the error class and the step denies. The approval view lists the earlier actions (`history`,
above).

## Replaying failed events

A third app, `GAWE_APP=gawe.apps.event_replay:bundle` (M25), replays a tenant's dead-lettered
billing events. It has no Reader: an operator holding `billing_operator` starts a run with the
profile `event_replay` and an objective, say "replay the failed invoice.paid events for customer X
since the outage".

- `events.list_failed` (read) takes optional `customer`, `type`, `since` and `until` and returns
  each failed event's id, type, customer, amount, failure time and status, plus `event_ids`. Never
  the payload, which whoever sent the webhook wrote.
- `billing.replay_events` (write) takes `event_ids`. Preparation adds the run's tenant and
  freezes each event from the billing platform's record: revision, customer, amount, destination
  and delivery key, plus the batch's `count`, `total`, `customers` and `customer_count`. The
  approval card shows the frozen batch as a table.

Rules, with tenant settings `automatic_events` (10), `automatic_total` (1,000), `approval_events`
(100) and `approval_total` (25,000): within the automatic limits and for one customer the batch
runs; above them, or for more than one customer, it waits for a `finance_approver`; above the
approval limits, or over what is left of the platform's daily limit (`billing.remaining_today`,
50,000 per tenant by default), it is denied. A platform without a limit leaves replay denied.

The platform applies the batch whole or not at all, once per GAWE key, each event under its own
delivery key, and reserves the total against the day's limit in the same transaction. Error
codes on the step:

| Code | Meaning |
|---|---|
| `event_not_found` | an unknown id, or one of another tenant (preparation) |
| `event_not_failed` | an event no longer dead-lettered (preparation or write) |
| `batch_invalid` | an empty batch, or an id named twice |
| `nothing_to_replay` | every proposed event was already delivered |
| `event_changed` | an event changed after preview; nothing applied |
| `daily_limit_exceeded` | the batch no longer fits what is left of the day; nothing applied |

`python -m bench replay` runs nine scripted cases with expected records; no model is called.

## Tracing a step

`GET /v1/runs/{id}/steps/{step_id}/trace` joins what GAWE stored about one step, by the hash or key
that links each record to it (M23). Another tenant's run, or a step not in the run's current plan,
is a `404`.

| Field | What it holds |
|---|---|
| `tool`, `tool_version`, `status`, `error` | the step |
| `args_hash`, `action_hash` | the hash of its resolved arguments, and its action hash |
| `superseded_hashes` | earlier action hashes a recorded recipient change replaced |
| `generation` | how many times the step's authorization was invalidated and asked again (M39) |
| `decision` | outcome, rule ids, approver role, the hash it's bound to, `signature_valid`, and `audited` (its `policy.decided` event is in the trail) |
| `approvals` | each approval: id, hash, `current` (bound to the current hash), role, who asked and when, the decision, who and when, `request_seq` (the step's request order; the latest counts), `voided_at` and `void_reason` when voided, `audited` (a person's decision and comment match `approval.decided`; a closure by GAWE and its code match `approval.closed`; a void matches `approval.voided`) |
| `attempts` | each attempt: number, status, operation key, the hash that key derives from (`null` when none), the generation of that key, error code, output hash, times |
| `conditions` | the step's `condition.checked` events, counted by result |
| `handoff` | the hand-off, if the step is prepare-only |
| `readback` | each read-back job: id, operation key, plan version, hash, `generation`, `current`, `superseded` (an earlier generation's intent), outcome and code |
| `gaps` | each link that's missing or doesn't match, by code; empty when every link holds |

The audit trail keeps only payload hashes, so the trace rebuilds the payload each record should
have produced and looks its hash up; a record with no matching event is a gap. A recipient change
(M16a) is the one legitimate way a step's hash changes: a hash is superseded only when an attempt
or read-back job for it ended `recipient_changed`. Records bound to a superseded hash are shown,
not current, and aren't gaps. Likewise every generation's keys are joined (M39): an earlier
generation's read-back job is `superseded`, not a gap, and a voided approval never counts as the
approval a send relied on.

| Gap | Meaning |
|---|---|
| `decision_missing` | the step is past policy but has no decision |
| `decision_for_other_step`, `decision_hash_mismatch` | the decision names another step or another action |
| `decision_signature_invalid` | the decision's signature doesn't verify |
| `decision_not_audited`, `approval_not_audited` | a record with no matching audit event |
| `approval_missing` | the decision needs an approval and none is bound to the current hash |
| `approval_hash_mismatch` | an approval bound to a hash that is neither current nor superseded |
| `attempt_key_mismatch` | an attempt's operation key derives from no known hash |
| `dispatched_after_denial`, `dispatched_without_approval`, `dispatched_after_handoff` | an attempt for the current hash that its decision, approvals or hand-off didn't allow |
| `condition_not_checked` | dispatched, with conditions declared, and no check recorded |
| `handoff_missing` | the step is handed to a person but carries no hand-off |
| `readback_hash_mismatch`, `readback_plan_mismatch`, `readback_key_mismatch` | a read-back job for another action, plan version or operation key |
| `readback_missing` | a write that was dispatched with no read-back job for the current action |

The trace carries hashes, ids, codes and times only: never argument values, model text or read-back
evidence. It reads GAWE's own records, so it can't link what happened outside GAWE beyond what the
read-back saw.

## Verifying the audit trail

`GET /v1/runs/{id}/audit/verify` recomputes every hash in the run's chain. When the server keeps
anchors (`GAWE_ANCHOR_SINKS`), each finished run's last event is copied outside the database, and
the response also says how the chain compares with that copy:

```json
{
  "ok": true, "checked": 14, "head": "...", "failed_seq": null, "reason": null,
  "anchor": {
    "status": "matched", "source": "stored", "sink": "file", "external": false,
    "seq": 14, "anchored_at": "...", "timestamped_at": null, "events_after_anchor": 0
  }
}
```

| `anchor.status` | Meaning | `ok` |
|---|---|---|
| `none` | No anchor for this run (anchoring is off, or the run has not finished) | the chain decides |
| `matched` | The chain reaches the anchored event unchanged | the chain decides |
| `mismatch` | The chain is shorter than the anchor, or the event there has changed: history was truncated or rewritten | `false` |
| `evidence_invalid` | The stored anchor fails its own check (wrong run or tenant, altered digest, bad signature) | `false` |
| `unavailable` | The anchor could not be read or checked right now | the chain decides |

* `events_after_anchor` counts events added after the anchor, such as an approval decided just as
  the run ended. They are reported, not treated as a failure.
* `external` is `true` only when someone other than us vouches for the anchor: the `rfc3161` sink,
  whose signed timestamp from DigiCert or Sectigo is re-checked against pinned roots on every
  verify. `timestamped_at` is the authority's time. The `file` sink is not external.
* An auditor who kept their own copy of an event's position and hash can check against it instead:
  `?anchor_seq=14&anchor_head=<64 lowercase hex>`. Both are required together; the response then
  has `source: "caller"`. A hash that was sent is never echoed back.


`GET /v1/runs/{id}/events` returns `text/event-stream`:

```
id: 7
event: audit
data: {"seq":7,"type":"policy.decided","actor":"gawe.orchestrator","payload_hash":"...","hash":"...","ts":"..."}

event: end
data: {"status":"completed"}
```

* Events replay from the start. Reconnect with `Last-Event-ID: <seq>` (or `?after=<seq>`) to resume.
* `: keepalive` comments are sent while idle. The stream ends with `event: end` when the run is
  finished, or after one hour (reconnect to continue).
* Events carry hashes and ids only. Fetch `GET /v1/runs/{id}` for the current state.

## What responses never contain

Uploaded documents, Reader findings, prompts, model output, policy signatures, tool outputs.
Resolved tool arguments appear in full only in the approval and hand-off views, because an
approver has to see what they are approving and a person doing it by hand has to see what to do. Verification records (on the run view and at `/verification`) are the
other place argument values appear, along with M27’s validated `record_evidence` projection: the bounded fields a read-back compares, such as accepted
email recipients, contract id, risk level, account, system, level, signer and deal value. Email
subject and body and CRM summaries appear only as digests. They are visible to users in the run's
tenant, like the run itself. An approver's reason (M34) appears on the run view and on the decided
approval, visible the same way; the audit trail keeps only its hash.

A step's `policy_checks` name the rule, the argument path, the operator and whether the value was
unreadable; never the value or the operand. Review items carry ids, the day, a reason and, for a
sample, the sample key's id; never argument values. A settings dry run (M30) carries runs, steps, tools, outcomes, rules
and roles; never argument values. Settings values themselves are shown to admins and security
approvers, on the settings routes and in a settings approval.

## Startup recovery

When the API starts it drives every run that a previous process left unfinished (`created`,
`planning`, `running`, `paused_for_approval`, `waiting_verification`), oldest first, up to 200.
This is safe to repeat: a step is claimed once and tools receive an idempotency key, and a write
with persisted intent is only ever read back, never sent again. Set `GAWE_AUTO_RESUME=0` to turn
it off. The verification sweep (below) starts with the API regardless and also finishes evidence
for runs that ended (for example, were cancelled) while a read was pending.

## Failed sign-in limit

Failed authentications are counted per client address in memory. `GAWE_AUTH_FAIL_LIMIT` (default 20)
failures within `GAWE_AUTH_FAIL_WINDOW_SECONDS` (default 300) return 429 with `Retry-After` until the
window passes. Successful requests are not counted. The count resets when the process restarts, and
behind the UI all users share one address. In OIDC mode, refused sign-in finishes count too. Password guessing
happens at the provider, but bad session or script tokens still count against the UI's address.
A run that ends has its open approvals closed (rejected by `gawe.system`, audit event
`approval.closed`), so none can be approved afterwards.

## Independent write verification

`GET /v1/runs/{id}/verification` returns tenant-protected verification records, including the
plan/step identity, action hash, engine-derived operation key, authorization `generation` (M39),
original deadline, due time, outcome, protocol error (when present), and bounded
expected/observed evidence. The record of the step's current generation appears on the step as
`verification`; an earlier generation's stays in this list.
Text such as email subject/body and CRM summaries is represented by digests. Audit events carry
only an evidence digest and status/code, not this structured evidence.

A write awaiting system visibility is `awaiting_readback`, and its run is `waiting_verification`.
No further work starts while the run waits. Independent disagreement is `verification_blocked`
and fails the run. Unresolved verification at the original five-minute deadline becomes
`verification_unknown`, with terminal run status `unknown`: the action may have occurred and is
not automatically repeated. Output-schema failures remain protocol failures even when read-back
confirms the effect. An unexpected returned record id cannot select the record to verify.

Explicit resume and startup recovery use the same read-only resolver. A dispatched operation can
be read after approval expires; expiry cannot authorize another write. Cancellation keeps pending
reconciliation and never resumes downstream work. The scheduled sweep below revisits delayed
observations without any request.

Verification records retain their original deadline and are selected by the current action hash
on each step, so a recipient refresh does not display an older action's evidence as current.
Explicit resume on a terminated run may finish pending evidence; it cannot restart its plan.
When anchoring is configured, post-terminal evidence extends the protected history with a linked
checkpoint after checking the existing protected prefix. Earlier checkpoints remain in the file;
a signed timestamp checkpoint needs a fresh token for its own digest.

## Scheduled verification sweep (operators)

The API process runs a maintenance runner through its lifespan: one tick at startup, then every
`GAWE_MAINTENANCE_INTERVAL_SECONDS` (default 30), whether or not requests arrive. Shutdown stops
scheduling, lets a tick in progress finish and releases the runner's thread. There are four job
kinds:

- `write_readback`: independent verification of each write, described below.
- `grant_expiry`: revokes a grant at its end date (apps that grant access).
- `daily_review`: each tenant's next-day review.
- `people_changes`: settles people changes no run drives (OIDC mode); see
  [Changing people](#changing-people-m33).

Each tick claims due jobs in pages of `GAWE_MAINTENANCE_BATCH_SIZE` (default 50, at most
500) up to `GAWE_MAINTENANCE_MAX_JOBS` (default 500, at most 10000) per tick, in due-time order.
A claim is a short lease taken by compare-and-set on the job's revision, so any number of API
processes or one-shot sweeps can run at once: a lost claim is counted as `contended`, and a
runner whose lease expired cannot overwrite a newer result. A job that fails goes to the back of
the queue for one interval, so it cannot starve later work.

`GAWE_VERIFICATION_DEADLINE_SECONDS` (default 300, from 30 to 3600, and longer than the interval)
is fixed into each write's intent before dispatch; changing it affects only later writes.

For each due job the runner reads through the same resolver as explicit resume and startup
recovery. Agreement succeeds and continues the run's existing plan through the normal executor
gates (policy, approvals, authorization for any new dispatch); disagreement blocks and fails the
run; the deadline turns unresolved verification into `verification_unknown` and the run into
`unknown`. In the API the continuation runs on the background worker pool, not on the sweep's
thread, so a slow next step cannot delay ticks or heartbeats; until it is acknowledged the job is
moved back one interval and handed over again, which is harmless because each run is driven by
one worker at a time. The one-shot sweep continues inline before it exits. The runner has no write path: a dispatched write is never sent again, including after
its approval expired while the result was invisible. Cancelled, failed, denied and unknown runs
are only reconciled, never resumed, and the runner never plans a run.

One pass without the API, against the configured Postgres stores:

```sh
make sweep        # = python -m gawe.maintenance sweep --once
```

It reads the API's settings (`GAWE_APP`, `GAWE_POLICY_SIGNING_KEY`, the database variables and
`GAWE_DEMO_DIR`, so the mock systems reopen the same state directory as the API). It refuses
`GAWE_STORE=memory`, because a separate process cannot see an in-memory store; the API's own
schedule covers memory mode. It constructs no model provider and plans nothing. It prints one JSON
heartbeat per job kind and exits 0 when all are ok, 1 when the tick failed and 2 on bad settings.

### Grant expiry

Every grant from `iam.grant_access@2.0.0` has an `expires_at`, from the tenant's grant lifetime
(default 7 days, 1 hour to 30 days). The IAM system treats it as inactive from then on. The
`grant_expiry` job is created before the grant is written and is due at `expires_at`. It revokes
the grant with its own operation key and finishes only when the IAM system reads the grant back as
revoked, or as never granted. It then audits `grant.revoked` on the grant's run and refreshes the
run's anchor if the run has ended. Grants from cancelled runs are revoked too. Renewal is a new
request; there is no extend.

### Grants made before M16b

Grants from `iam.grant_access@1.0.0` have no end date, and the IAM system has nowhere to keep one.
`python -m gawe.maintenance end-old-grants` gives each of them one, on the durable stores like
`sweep --once`:

- It finds them in GAWE's own records: each 1.0.0 grant step GAWE sent (succeeded, or with its
  outcome left unknown or blocked) and the execution that sent it, whose key is the key the IAM
  system knows the grant by. Grants GAWE didn't make are never touched.
- The end date is the later of when the grant was made plus the grant lifetime the app uses
  today, and now plus a notice period (`--notice-days`, 7 by default, 1 to 30). No old grant
  outlasts a new one made the same day, except by the notice.
- Without `--apply` it prints one JSON line per grant (tenant, run, step, when made, end date,
  `rule`: `lifetime` or `notice`, and whether its job exists) and a total, and writes nothing.
  It never prints the grant's email, system or level.
- With `--apply` it adds a `grant_expiry` job for each grant, due at its end date, and audits
  `grant.end_date_set` on the grant's run (step, grant key, end date, rule, notice days). Running
  it again adds nothing: a grant that has its job keeps the date it was given.
- From then on it's an ordinary expiry: the sweep revokes at the end date and finishes when the
  IAM system reads the grant back as revoked or never granted, then audits `grant.revoked`.
- The IAM system doesn't know these dates, so the expiry heartbeat's overdue count adds old-grant
  jobs past their end date and not done. A grant whose job is missing isn't counted.

Exit status 0, or 2 for a configuration error (memory stores, a notice outside 1 to 30, an app
that makes no grants).

### Next-day review

At 01:00 UTC each tenant's `daily_review` job reviews the previous UTC day. Each tick schedules
the last seven days, so a sweep that was down catches up. For each run with a policy decision
that day, the review:

- checks the audit chain;
- rebuilds each stored decision's audit payload and matches it to an event;
- verifies the signature and the action hash over the stored arguments;
- evaluates automatic actions that ran again under today's rules.

Findings are recorded as review items with a reason:

- `audit_mismatch`, `superseded`, `signature_invalid` or `action_mismatch` for tampering checks;
- `rules_changed`, `inputs_changed` or `rules_may_have_changed` for re-evaluation;
- `sampled_low` for the sample.

The sample draws 5% of automatic low ratings with nothing flagged, using HMAC-SHA256 under
`GAWE_REVIEW_SAMPLE_KEY` over the action hash. The key is hex, at least 32 bytes, and must differ
from the signing key; `make env` generates one. Without it the review still runs, with the sample
off, and the API logs a warning. Each item gets one `review.flagged` or `review.sampled` audit
event on its run. The review never changes a run or a decision.

### Upgrading to M16b

- **Apply migration 0007** (`make migrate`). It lets review jobs belong to a tenant instead of a
  run and adds `review_items` (insert and verdict updates for `gawe_app`, no deletes). It also
  indexes `audit_events (type, ts)`. Downgrading to 0006 removes the review data.
- **Set `GAWE_REVIEW_SAMPLE_KEY`** (`make env-fill` adds one to an existing `.env`).
- **Drain pending steps of the 1.0.0 writes.** Only `crm.write_assessment@2.0.0`,
  `esign.send_for_signature@2.0.0` and `iam.grant_access@2.0.0` execute. A planned 1.0.0 step that
  never ran fails with `unsupported_tool_version`; a 1.0.0 write already sent still verifies
  against its earlier record.
- **End grants made before M16b** with `end-old-grants` (see [Grants made before
  M16b](#grants-made-before-m16b)). Until it runs they have no end date and never expire.
- Decisions recorded before M16b still verify and still authorize; new decisions are signed in
  format 2 and add the evaluated checks and the rule-set digest.

### Upgrading to email v2 and read-back

- **Drain or cancel pending `email.send@1.0.0` steps first.** Only `email.send@2.0.0` executes.
  A planned v1 step that never ran fails closed with `unsupported_email_version`; an in-flight v1
  send fails with `legacy_send_reconciliation_required` for an operator to investigate. Neither is
  resent or marked verified, and old hashes and signatures are not rewritten. Finished runs stay
  readable.
- **Apply migrations 0005 and 0006** (`make migrate`). 0005 adds step preparation metadata, the
  step's signed decision and per-approval snapshots; 0006 adds the verification states and the
  `maintenance_jobs` table, with grants for `gawe_app`. Downgrading past 0006 is refused: old code
  cannot represent waiting or unknown verification, so it needs a reviewed data migration.
- **Keep the mock system-state directory** (`GAWE_DEMO_DIR`). The mock directory, mail server and
  write targets keep their own operation records there, separate from the application ledger;
  the API and `make sweep` must point at the same one.
- A write that was in flight under the previous version, without a persisted dispatch intent, is
  flagged for investigation rather than given an invented deadline or verified from its reply.

### Heartbeat and alarm

Every tick logs one record per job kind on the `gawe.maintenance` logger, message
`gawe.maintenance.heartbeat {json}`, with the same fields as a `heartbeat` attribute:

```json
{"event": "gawe.maintenance.heartbeat", "kind": "write_readback", "status": "ok",
 "started_at": "...", "finished_at": "...", "duration_seconds": 0.02, "checked": 3,
 "outcomes": {"done": 1, "blocked": 0, "newly_unknown": 1, "still_waiting": 1, "failed": 0,
              "refreshed": 0, "continued": 0, "pending_continuation": 0, "skipped": 0},
 "errors": 0, "contended": 0, "scheduled": 0, "unresolved_total": 4, "unknown_total": 7,
 "overdue_active": null, "error": null}
```

Outcomes also include `revoked` and `not_granted` (grant expiry) and `reviewed` (the daily
review). `scheduled` counts jobs the kind created this tick. `overdue_active` is reported for
grant expiry only: grants past their end date that nothing revoked, read from the IAM system
itself, so a grant whose job is missing is counted too.

`unresolved_total` counts every job still waiting for a usable read; `unknown_total` counts every
terminal unknown, including acknowledged ones, so it never silently drops. A failed tick (for
example, the database is unreachable) logs at ERROR with `"status": "error"`, the exception class
in `error` and null totals; it is never reported as a successful tick with zero work. Heartbeats
carry counts, timings and kinds only: no recipients, arguments, bodies, run or tenant ids.
The same signals go to telemetry: `gawe.maintenance.heartbeat` (count by kind/status),
`gawe.maintenance.jobs` (count by outcome), `gawe.maintenance.backlog` (observed per ok tick,
`state=waiting|unknown`) and `gawe.maintenance.tick_seconds`.

Three separate alarm conditions (`gawe.maintenance.runner.assess` implements all three):

* **Unknown growing**: `unknown_total` at the latest `ok` heartbeat is larger than at the `ok`
  heartbeat before it. Ticks are succeeding but writes are ending without evidence.
* **Heartbeat stale, missing or failing**: no heartbeat for a kind within a few intervals
  (for example, 90 seconds at the default), none at all, or the latest has `"status": "error"`.
  The scheduler has stopped or cannot reach its stores; zero work cannot be told apart from silence.
* **Overdue grants**: `overdue_active` is above zero in the latest two `ok` heartbeats of
  `grant_expiry`. A grant outlived its end date and was not revoked.

Example queries:

```sh
# the latest heartbeats from JSON-lines logs
grep 'gawe.maintenance.heartbeat' api.log | tail -3 | grep -o '{.*}' | jq '{finished_at, status, unknown_total}'
```

```sql
-- unknown and still-waiting verification, by tenant
SELECT tenant_id, record->'result'->>'outcome' AS outcome, count(*)
FROM maintenance_jobs
WHERE record->>'kind' = 'write_readback'
  AND (record->'result' IS NULL OR jsonb_typeof(record->'result') = 'null'
       OR record->'result'->>'outcome' = 'unknown')
GROUP BY 1, 2;

-- results not yet continued (should drain within a tick or two)
SELECT job_id, run_id, due_at FROM maintenance_jobs
WHERE NOT continued AND record->'result' IS NOT NULL
  AND jsonb_typeof(record->'result') <> 'null'
ORDER BY due_at;
```

Routing these conditions to a pager is outside GAWE.

### What a result means

A recipient change found before sending blocks the send: nothing reaches the mail server, and the
step returns to policy and a fresh approval. A mismatch found by read-back after acceptance
(`verification_blocked`) means the effect already happened: the extra recipient received the
message or the record holds other values. Blocking the step does not undo it. `unknown` means the
effect may have happened and was not repeated. Read-back proves the mock target's record of the
operation; real mail and directory behaviour (delivery, forwarding, list membership) is not checked.


## Captured record fields and refusal comparisons (M27)

Approval views, run steps and matching verification views include optional `record_evidence`.
It is a display projection of saved evidence; fetching it never reads a live target or changes
an action, approval, diagnostic or audit record. Existing resolved arguments and verification
JSON remain available through their established API fields.

The projection binds to `action_hash`. A refusal has `code: record_changed | event_changed`
and observation `coverage: complete | partial | unavailable`. Complete means every target has
an observation, not that every target was readable. Records follow the authorized target order;
a partially observed batch includes its unobserved targets with explicit unavailable states.

Each record identifies `resource`, `subject`, and `guard_revision`, with a validated `snapshot`,
`observation`, comparison `rows`, and one of these states:

- `captured`: a saved snapshot shown before an action, without a refusal comparison.
- `changed` or `unchanged`: selected captured and observed fields differ or match. Either state
  leaves the revision-refused action refused; a fresh run is required to reassess it.
- `no_fields_tracked`: the app explicitly tracks no record fields, as with IAM account profiles.
- `snapshot_unavailable`: no trustworthy original capture is available, including old records.
- `observation_unavailable`: no usable saved observation; this never means unchanged.
- `record_missing`: the target was missing or outside the permitted scope when observed.

Fields distinguish `present: false`, a present `value: null`, and unavailable evidence.
Observations retain their saved time and `at_guard` or `after_refusal` timing. A later read is
not evidence of historical guard values. Matching fields in a later read do not establish what
those fields contained at refusal. Refresh never replaces the saved observation.

Undo snapshots are labeled `confirmed_original`, with the original capture timestamp, revision
and source action hash. The server validates them against the tenant-scoped immutable undo record.
The original snapshot revision can differ from `guard_revision`, which is the revision left by
the original write and required for restoration. A source hash alone is insufficient provenance.

Malformed, misbound, undeclared or unavailable evidence produces an unavailable view, without
exposing its values through this projection. The UI renders selected values as text, keeps
model-written prose collapsed, and adds no retry or reapproval controls. Its existing comparison
with the last approved call remains separate from the record-refusal comparison.
