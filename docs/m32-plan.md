# M32 build plan

Status: **Done.** Plan approved by the owner on 2026-12-03; S1–S7 committed and merged to main on 2026-12-03. It implements D1–D9 in
[m32-design.md](m32-design.md), approved by the owner on 2026-12-03 (revision 3). No paid model
calls; runs are driven by the scripted model.

## Working rules and verification

Work on the branch `oidc-sign-in`. Do not commit, stage or push; the owner reviews and commits
each checkpoint. One migration, 0014.

**Databases.** Migration and Postgres tests run only against a throwaway database:
- every script that calls Alembic or `psql` runs under bash with `set -euo pipefail`;
- before any Alembic call it checks that `gawe.db.session.database_url()` names the throwaway
  database, and stops otherwise;
- the dev database's Alembic version is recorded before and after each step, and must not move.

**Providers and credentials.**
- Keycloak runs locally in `docker compose` under the `oidc` profile. Its realm file holds test
  people and test passwords that work only against that local realm. They are test values for
  this project, kept in the realm file and never repeated in chat.
- Okta is optional. The owner signs up, creates the apps and puts the client ID and secret in
  `.env`. I never type a real password or handle a verification code.
- If Keycloak can't start in a step that needs it, that step's live part waits, and its offline
  part is reported alone.

Run S1–S7 in order and stop for owner review after each, with:
- the diff summary;
- the verification output, with a log in an ignored `bench-results/m32-sN-*.txt`;
- known limitations;
- a suggested one-line commit message.

If verification fails twice on the same step, stop and report. A change to approved semantics
needs a new owner decision; routine details may be settled here and recorded.

At each checkpoint run:
- `make check` and `make check-docs`;
- every benchmark group with identical records: `bench scripted` (38), `bench integrity` (23 and
  undo 4), `bench replay` (9), `bench record-changes` (18), `bench demo` (26). A step that moves
  one reports it first;
- `make test-schema` and `make test-integration` when Postgres code changes;
- `make ui-check` when the UI changes.

Token mode stays the default throughout. Every step must leave it, the demo and the benchmarks
unchanged.

## S1. Migration 0014 and the identity tables (D5)

- **Pre-checks**, which stop the migration with a list of what to fix:
  - two users in one tenant whose emails differ only by case;
  - `user_roles` rows joining a user and a role from different tenants.
- **`users`:**
  - `kind` and `status`, existing rows becoming active people;
  - email `NULL` for services only, by check;
  - the unique index on (tenant, `lower(email)`) in place of the old constraint;
  - unique on (tenant, id, kind).
- **`roles`:** unique on (tenant, id).
- **`user_roles`:**
  - the tenant, filled from the user;
  - foreign keys on (tenant, user) and (tenant, role).
- **New tables:** `user_identities`, `oidc_sign_ins` and `sessions`, with the keys and checks D5
  lists.
- **Grants:** the narrow grants in D5, with no DELETE. The schema test is extended to check each
  one.
- **Downgrade:** puts back the old constraint. It refuses if any email now differs from another
  only by case, or any service has no email.
- **Seed scripts:** `scripts/seed_dev.sql` and the demo's `seed-sql` write the `user_roles`
  tenant.
- **Tests:**
  - **Schema:** each pre-check refusing; upgrade, downgrade and upgrade on a seeded throwaway
    database; each new foreign key refusing a cross-tenant identity, session and role; two
    services with `NULL` email in one tenant; a person with `NULL` email refused.
  - **Grants:** the app role can't delete rows, or update any column outside D5's list.

Suggested commit: `feat(db): add identity, sign-in and session tables (M32 S1)`

## S2. Checking tokens, offline (D6, D7)

- **Dependency:** `PyJWT[crypto]` in the api extra.
- **`gawe.auth.oidc.discovery`:**
  - reads a provider's discovery document;
  - exact issuer match;
  - S256 present if methods are listed;
  - RFC 9207 support read from `authorization_response_iss_parameter_supported`.
- **`gawe.auth.oidc.keys`:** the key cache, from the discovery `jwks_uri` only, fetched again for
  an unknown `kid` at most once a minute per provider.
- **`gawe.auth.oidc.id_tokens`:** the ID-token profile in D6, with the nonce compared by hash.
- **`gawe.auth.oidc.machine`:**
  - access-token timing: no age limit;
  - the `rfc9068`, `keycloak`, `entra` and `okta` profiles, with `keycloak` and `okta` marked
    provisional;
  - opaque and encrypted values refused.
- **Bearer dispatch** (`gs_` prefix, three parts, or refused), as a function the API calls in S4.
- **A test issuer** (`tests/support/oidc_issuer.py`): its own RSA and EC keys, signs tokens with
  any header and claims, and serves discovery and keys through `httpx`'s mock transport. It also
  covers rotation and an unknown `kid`.
- **Tests:** every ID-token, machine-token and dispatch case in section 4 of the design. Each one
  calls GAWE's functions, not PyJWT, so the tests hold whatever the library does.

Suggested commit: `feat(auth): check ID tokens and machine tokens against provider keys (M32 S2)`

## S3. Sessions, roles, linking and operator commands (D2, D5)

- **`gawe.auth.sessions`** (Postgres):
  - creates `gs_` tokens and stores the hash;
  - the one-query check from D2 (not revoked, before expiry, within the idle limit, active
    person);
  - `last_used_at` written at most once a minute;
  - sign-out, and revoking every session of a user.
- **`gawe.auth.roles.DatabaseRoleResolver`:** a user's role names, joined within the tenant.
- **`gawe.auth.linking`:**
  - the first-sign-in transaction in D5, including the step-2 re-read and the unique-violation
    retry;
  - an ordinary sign-in with `FOR SHARE`.
- **`python -m gawe.admin`:** `invite`, `link`, `disable`, `enable`, `roles`, `add-service`,
  `sessions` and `prune`.
  - Each prints the database and tenant it will change and asks before writing; `--yes` skips
    the question in tests.
  - `disable` changes the status and revokes the user's sessions in one transaction.
- **Tests:**
  - linking, sessions and services-without-email as listed in the design;
  - **concurrency on Postgres**, with two connections and a barrier:
    - two first sign-ins by one person meeting on the lock;
    - two subjects racing for one invite;
    - `disable` against a first sign-in and against an ordinary sign-in, in both orders.

Suggested commit: `feat(auth): sessions, database roles, invite linking and operator commands (M32 S3)`

## S4. The API (D1, D2, D3, D4, D7)

- **`Authenticator`:** an interface. `TokenAuthenticator` is unchanged; `OidcAuthenticator` uses
  S2's dispatch and S3's sessions and resolver.
- **`Identity`:**
  - gains `kind` (default `person`) and an end time (default none), so token mode and the
    benchmarks build it as today;
  - `create_app` takes the interface.
- **Config:**
  - `GAWE_AUTH=tokens|oidc`, `GAWE_OIDC_PROVIDERS`, `GAWE_SESSION_SECONDS` and
    `GAWE_SESSION_IDLE_SECONDS`;
  - OIDC refuses to start on the memory store (D3);
  - the provider file's startup checks (D4);
  - the client secret is read from the named environment variable, never logged and left out of
    `repr`.
- **Routes:**
  - `GET /v1/auth/providers` (no sign-in);
  - `POST /v1/auth/oidc/start`;
  - `POST /v1/auth/oidc/finish`, which:
    - uses the request once, atomically;
    - checks the provider name and `iss` (RFC 9207);
    - exchanges the code at the stored provider with the stored redirect address and verifier;
    - checks the ID token, links, and opens a session;
  - `POST /v1/auth/signout`.

  These routes answer 404 in token mode.
- **Services (D7):**
  - the allowed-route list in the identity check;
  - `_service_run` for reading, cancelling and streaming;
  - the run list filtered by starter in both stores' queries;
  - `_require_owner_or_admin` checking kind first.
- **The event stream (D2):**
  - rechecks the caller every 5 seconds, and fails closed on an error or a recheck over 2
    seconds;
  - checks the end time before each batch;
  - sends a `signed_out` end event.
- **Tests:**
  - the sign-in flow cases, against S2's test issuer acting as the provider;
  - every service case, including walking `app.routes` so an unclassified route fails;
  - the stream cases, with an injected clock and short intervals;
  - token mode unchanged: the existing API tests pass untouched.

Suggested commit: `feat(api): OIDC sign-in, sessions, service identities and stream revocation (M32 S4)`

## S5. The UI (D8)

- **Sign-in page:** one button per provider in OIDC mode, and the token box only in token mode.
- **`/auth/callback/[provider]`:**
  - checks the state cookie (state plus provider), then deletes it;
  - sends the provider from the path, the code, the state and `iss` to the API;
  - sets the session cookie, its lifetime taken from the session's expiry.
- **The stream route:**
  - passes the `signed_out` end event along;
  - on a 401 at reconnect, the page sends the person to sign in.
- **Sign-out:** calls the API, clears the cookie, and says it doesn't sign the person out of
  their provider.
- **Tests (vitest):**
  - a state cookie missing, mismatched, or for another provider;
  - the session cookie's lifetime;
  - the stream end event;
  - the token-mode page unchanged.
- `make ui-check` and the build.

Suggested commit: `feat(ui): provider sign-in, per-provider callbacks and session end handling (M32 S5)`

## S6. Keycloak and live tests (D9)

- **`docker-compose.yml`:** Keycloak under the `oidc` profile, pinned to a version, with the
  realm imported at start. `docker compose up` alone is unchanged.
- **The realm file** has:
  - two people (case manager, legal reviewer), with verified emails;
  - two script clients with service accounts;
  - the UI's client, with one callback address;
  - the API audience.
- **`make oidc-dev`:**
  - starts Keycloak;
  - writes the provider file;
  - prints the `.env` lines to add;
  - runs `invite` and `add-service` against the dev database after the usual target check.
- **Confirm the `keycloak` profile** against real service-account and person tokens: `sub`,
  `azp`, the payload `typ` and the audience. If a claim differs from the design, the profile
  follows the real token and the difference is recorded. If no safe rule exists, it ships as
  unsupported, and the owner decides whether S6 continues.
- **Live tests** (`GAWE_OIDC_LIVE=1`, skipped without it):
  - **sign-in:** a full sign-in through Keycloak's login form, driven over HTTP with the realm's
    test people;
  - **approval:** the second person approves the first one's run;
  - **scripts:** a script run, and the second script refused the first one's run;
  - **sign-out and `disable`:** each ends an open stream within the bound, and `disable`
    refuses the next request;
  - **provider-side disable:** with a 60-second session, disable the person in Keycloak's admin
    API while their Keycloak session is live, let the GAWE session expire, then sign in again
    through that Keycloak session. The result is recorded either way.
- **Optional, the owner's org:** the same sign-in against Okta Integrator Free, and the `okta`
  profile confirmed or left provisional.

Suggested commit: `test(auth): Keycloak realm, oidc-dev and live sign-in tests (M32 S6)`

## S7. Docs, negative matrix and verification

- **Docs:**
  - API docs: authentication rewritten for both modes, the auth routes, and what services may
    do;
  - the threat model: T12 rewritten for token mode as development only; new rows for forged or
    confused tokens, login CSRF and mix-up, linking by email, stolen and revoked sessions, and
    service identities, each naming its tests for `check-docs`;
  - `docs/oidc.md`: Keycloak, any other provider, the machine-token profile table, and S6's
    provider-disable result;
  - the README;
  - the roadmap: the M32 row; the Pilot-ready line without "waits for a design partner"; known
    limits (API tokens line);
  - both completion records.
- **Negative matrix** on copies of the tree, after a passing control: every mutation in section 4
  of the design.
- Every check above, the live tests with Keycloak, and the benchmarks.

Suggested commit: `docs: record verified M32 results`

## Approval and progress record

- Phase 2: design D1–D9 approved by the owner on 2026-12-03 (revision 3), with PyJWT, no forced
  re-authentication, and tenant keys on `user_roles`.
- Phase 3: this plan, approved by the owner on 2026-12-03.
- S1: built 2026-12-03, reviewed and committed by the owner.
  - Migration 0014 (`migrations/sql/0014_identity.sql`, `migrations/versions/0014_identity.py`)
    as planned. Constraint and table names follow the design.
  - Settled here:
    - **Pre-checks as a function.** `identity_integrity_problems()` lists case-only email clashes
      and cross-tenant roles. The migration refuses while it returns rows, and operators can call
      it.
    - **Two guards beyond the grants:**
      - the app role may only move a person from invited to active (a trigger; other status
        changes are the operator's);
      - sign-in requests are used once, sessions are revoked once, and a session's last use
        never goes back, for every role.
    - **Two plan items not needed:**
      - The demo's `seed-sql` writes no `user_roles`, so it needed no change.
      - The downgrade doesn't check emails: the old rule is case-sensitive and so looser. It
        refuses only while service users exist, since they have no email. A downgrade drops
        links, sign-ins, sessions, kinds and statuses.
  - Verification:
    - **Schema tests:** 202 checks (150 before), with `tests/sql/test_identity.sql` new.
    - **Alembic round trip** on a throwaway database:
      - a case-only clash refused;
      - 0013 to 0014 with the old seed, `user_roles` tenants filled;
      - the new seed run again;
      - a service blocking the downgrade;
      - 0014 to 0013 back to the old schema, then to 0014 again.
    - **The dev database** stayed at 0012, where it already was, behind 0013.
    - `make check` 3878 passed, 121 skipped; Postgres 172; check-docs 343/0.
    - **Benchmarks:** scripted 38 identical to M31's records; integrity 23; undo 4; replay 9;
      record-changes 18; demo 26.
- S2: committed on 2026-12-03.
  - **`PyJWT[crypto]>=2.10`** in the api extra (2.15.1 installed).
  - **`gawe.auth.bearer`:** sorts Bearer values with full matches (a trailing newline is
    refused). A `gs_` value never reaches the profiles, even when shaped like a JWT.
  - **`gawe.auth.oidc`:**
    - `discovery`: exact issuer; https only, or http to this machine; S256 when methods are
      listed; at least one allowed ID-token algorithm; the authorization code flow; RFC 9207
      support read only from the JSON value `true`.
    - `keys`: the key cache.
    - `verify`: the shared checks.
    - `id_tokens` and `machine`: the D6 and D7 profiles. Each refusal has a fixed code that
      never carries the token.
  - **Settled here:**
    - **The test issuer** is `tests/oidc_issuer.py`, beside `tests/helpers.py`, not under
      `tests/support/`.
    - **Header rules:** a header with `jku`, `x5u`, `jwk` or `crit` is refused, so nothing in a
      token can point GAWE at another key.
    - **Key cache:**
      - the key's type must suit the algorithm, and a key's own `alg`, if set, must match;
      - private or symmetric keys in a set are ignored;
      - the set is refreshed on use once it is an hour old, so a withdrawn key stops working
        within the hour.
    - **Verified email:** only the JSON value `true` counts as verified, never the string
      `"true"`.
    - **Refusal codes:** an `iat` in the future is refused as `not_yet_valid` (PyJWT's error
      surfaces first), not `issued_at`.
  - **Not yet here:** the registered-subject and client-match checks, which need the database
    (S3) and the API (S4).
  - **Verification:**
    - 92 new unit tests;
    - `make check` 3970 passed, 121 skipped (92 more than S1);
    - lint and mypy clean; check-docs 343/0;
    - benchmarks: scripted 38 identical to M31's records; integrity 23; undo 4; replay 9;
      record-changes 18; demo 26.
- S3: committed on 2026-12-03.
  - **`gawe.auth.sessions`:**
    - `SessionStore` opens a session inside the caller's transaction and stores only the
      token's SHA-256.
    - `check` is one query, needing an active person, the session not revoked and inside both
      limits (one hour absolute, 30 minutes idle). It writes the last use at most once a
      minute.
    - `revoke_user_sessions` revokes in the caller's transaction, so disabling and revoking
      commit together.
  - **`gawe.auth.roles`:** `RoleResolver` and `DatabaseRoleResolver`, which joins roles within
    the user's tenant.
  - **`gawe.auth.linking`:**
    - `sign_in_person` follows D5's four steps.
    - A clash on (issuer, subject) retries once as an ordinary sign-in.
    - A clash on the user is refused as `already_linked`.
    - `find_service` needs a registered service identity with the same client ID and an
      active user.
    - `service_is_active` is for a stream's recheck.
  - **`gawe.admin`:**
    - `python -m gawe.admin` with `invite`, `link`, `disable`, `enable`, `roles`, `sessions`,
      `add-service`, `prune` and `check`.
    - Each writing command prints the database and tenant, and asks unless `--yes`.
  - **Settled here:**
    - Inviting an unlinked person again re-invites them. Inviting a linked or disabled
      person is refused (enable a disabled person instead).
    - `enable` makes a linked person active and an unlinked one invited.
    - A role is created in the tenant the first time it is granted. Role names are lowercase
      letters, digits and `_`.
    - `prune` deletes sign-in requests and ended sessions older than 30 days by default.
  - **Not yet here:** the API routes, the cookie and stream rechecks (S4), and the
    registered-subject check wired to machine tokens (S4).
  - **Verification:**
    - **Postgres:** 36 new tests in `tests/contract/test_identity_postgres.py`, on the
      fixture's throwaway schema.
      - They cover sessions, roles, linking, services and the commands.
      - They cover races: two first sign-ins by one person, two subjects for one invite, and
        disabling while signing in.
      - They cover lock order, where a held lock makes a sign-in wait.
      - Postgres 208 passed (172 before).
    - **`make check`:** 3970 passed, 157 skipped. The 36 new tests are skipped without
      Postgres, so line coverage reads 90% (92% before).
    - lint and mypy clean on the new modules; check-docs 343/0.
    - **Benchmarks:** scripted 38 identical to M31's records; integrity 23; undo 4; replay 9;
      record-changes 18; demo 26.
    - **The dev database** stayed at 0012.
- S4: committed on 2026-12-03.
  - **`Identity`** gains `kind` (default `person`) and `ends_at` (default none).
    `create_app` takes the `Authenticator` interface. `TokenAuthenticator` is unchanged, and
    it doesn't recheck streams.
  - **`gawe.auth.providers`:** the provider file and D4's startup checks.
    - The client secret is read from the named variable and kept out of `repr`.
    - `connect` reads each discovery document.
  - **`gawe.auth.flow`:** `SignInFlow`, D1's start and finish.
    - Finish uses the request in its own committed transaction before anything else.
    - It checks `iss` before the code exchange.
    - It refuses if the operator changed the provider's issuer, client, callback address or
      tenant between start and finish.
  - **`gawe.auth.authenticator`:** `OidcAuthenticator`.
    - A machine token's unverified `iss` only picks the provider whose profile then checks it.
    - The service must be registered and active in that provider's tenant.
  - **Routes:**
    - `GET /v1/auth/providers`, `POST /v1/auth/oidc/start`, `POST /v1/auth/oidc/finish` and
      `POST /v1/auth/signout`. All four are 404 in token mode.
    - A refused finish answers 401 `sign_in_refused` and counts against the failure throttle.
      Its reason is logged as a fixed code.
  - **Services:**
    - `SERVICE_ROUTES` in the identity check;
    - `_own_run` answers 404 on another user's run;
    - the run list is filtered by starter in both stores before the limit;
    - `_require_owner_or_admin` checks the kind first.
  - **Streams:**
    - the end time is checked before each batch;
    - the caller is rechecked every 5 seconds, never recording use;
    - an error, or a recheck over 2 seconds, ends the stream with `signed_out`.
  - **Config:** `GAWE_AUTH`, `GAWE_OIDC_PROVIDERS`, `GAWE_SESSION_SECONDS` and
    `GAWE_SESSION_IDLE_SECONDS`.
    - OIDC refuses the memory store.
    - Every provider's tenant must exist at startup.
  - **Settled here:**
    - **Token-endpoint client authentication:** `client_secret_basic` by default (values
      form-encoded, per RFC 6749), or `client_secret_post` per provider (`token_auth`).
    - **Scope:** `openid email profile`.
    - **Starting an unknown provider** is 404.
    - **Sign-out** always answers 204, so it says nothing about whether a session was open.
    - **Routes:** the four auth routes were added to the controls test's route list. They
      write sign-in requests and sessions only.
    - **The `iat` clock:** PyJWT checks `exp`, `iat` and `nbf` against real time, and GAWE
      checks them again with its own clock (S2). Tests that move the clock sign provider
      tokens at real time.
  - **Not yet here:** the UI (S5), Keycloak and live tests (S6), docs and the negative matrix
    (S7).
  - **Verification:**
    - **New tests:**
      - `tests/api/test_http_services.py` (16): every route classified, services refused
        off-list, ownership, streams;
      - `tests/unit/test_oidc_config.py` (30): the provider file, discovery refusals, the RFC
        7636 vector, the startup settings;
      - `tests/contract/test_oidc_api_postgres.py` (32): the flow end to end, sessions,
        services, open streams;
      - the run store filtered by starter, in memory and Postgres.
    - **`make check`:** 4014 passed, 190 skipped. The 3 startup tests were added after it
      started, and pass on their own (30/30 in the file). Lint is clean, and mypy is clean
      on 206 files.
    - **Postgres:** 242 passed (208 before). check-docs 343/0.
    - **Benchmarks:** scripted 38 identical to M31's records; integrity 23; undo 4; replay 9;
      record-changes 18; demo 26.
    - **The dev database** stayed at 0012, with no leftover test schemas.
- S5: committed on 2026-12-03.
  - **Sign-in page:** asks the API which mode it runs in.
    - In OIDC mode, `GET /v1/auth/providers` lists the providers, shown as one button each,
      with no token box.
    - In token mode the same call answers 404, and the token box shows as before.
    - If the API is unreachable, the page shows neither and says so.
  - **`beginSignIn`:** starts the sign-in at the API, then sets the state cookie
    `gawe_signin` (`provider:state`; httpOnly, `SameSite=Lax`, path `/auth/callback`, ten
    minutes) and redirects to the provider.
  - **`/auth/callback/[provider]`** (`lib/callback.ts`):
    - checks the cookie's provider against the path and its state against the response, in
      constant time;
    - deletes the cookie whatever happens;
    - sends the provider from the path, the code, the state and `iss` to the API;
    - sets the session cookie with its lifetime taken from the session's expiry.
  - **Streams:**
    - the stream route passes a 401 through, and the API's `signed_out` end event passes
      along in the body;
    - on the run page, `signed_out` goes to the sign-in page, and a stream the browser gave
      up on re-renders the page, which sends an ended session to sign in.
  - **Sign-out:** in OIDC mode it ends the GAWE session at the API, then clears the cookie.
    The sign-in page then says the person may still be signed in at their provider.
  - **Settled here:**
    - The UI learns the mode from the API, not from its own setting.
    - The state cookie's path is limited to the callbacks.
    - The sign-in page's messages are fixed text, chosen by a code and never taken from the
      provider.
    - Refusals redirect to `/login?error=<code>`.
  - **Not yet here:** the README and docs (S7); a live run against Keycloak (S6).
  - **Verification:**
    - **`make ui-check`:**
      - types clean;
      - model tests 99/99 (13 new: the callback check, the cookie lifetime, notices, the
        sign-in calls);
      - render tests 51/51, with 16 new in 3 files: the callback handler, the sign-in page in
        both modes, the live stream's endings;
      - the build lists `/auth/callback/[provider]`.
    - **`make check`:** 4017 passed, 190 skipped; check-docs 343/0.
    - **Benchmarks:** scripted 38 identical to M31's records; integrity 23; undo 4; replay 9;
      record-changes 18; demo 26.
    - No Python or database change, so the Postgres suite wasn't needed.
- S6: committed on 2026-12-03.
  - **Keycloak:** `quay.io/keycloak/keycloak:26.8.2` in `docker-compose.yml` under the `oidc`
    profile, bound to 127.0.0.1:8080, in dev mode, with the realm imported at start. Plain
    `docker compose` still lists only Postgres.
  - **`keycloak/gawe-realm.json`** (with a README), all test values made by a script and never
    shown in chat:
    - alice@dev.test and bob@dev.test, matching the dev seed, with verified emails;
    - `gawe-ui` (code flow, PKCE S256, one callback);
    - `gawe-script-a` and `gawe-script-b` (service accounts, audience `gawe-api`);
    - `gawe-live-admin`, which can view and manage users, for the live tests.
  - **`make oidc-dev`** (`scripts/oidc_dev.py`):
    - starts Keycloak;
    - prints the database and tenant, needs migration 0014 and asks first;
    - writes `.oidc-dev/providers.json` (ignored by git);
    - invites both people and registers both scripts; running it again leaves registered
      scripts as they are;
    - prints the `.env` lines.
  - **`make test-oidc-live`:** `tests/live/test_oidc_keycloak.py`, with `GAWE_OIDC_LIVE=1` and
    the contract tests' throwaway schema.
  - **The `keycloak` profile is confirmed:**
    - **Service-account tokens:** header `typ` `JWT`, payload `typ` `Bearer`, `azp` = the
      client (a `client_id` claim is also present), `aud` holding `gawe-api` (and `account`),
      and `sub` the service account's user ID. This matches the design.
    - `PROVISIONAL` is now Okta only.
    - **A person's access token**, with `gawe-api` in its audience by the realm's design,
      passes the profile and is refused by the registration, as D7 says.
    - **An ID token sent as a Bearer token** is refused on its audience first.
  - **Results** (`bench-results/m32-s6-live-record.json`):
    - a full sign-in through Keycloak's login form;
    - the second person approving the first one's run;
    - script A's run, which script B gets 404 for, and a script refused the approvals route;
    - sign-out and `disable` each ending an open stream in 5.0 seconds (bound 6), with
      `disable` refusing the next request;
    - **provider-side disable:** Keycloak refused to sign the person in again through their
      still-open Keycloak session. It showed its login form and issued no code.
  - **Settled here:**
    - **Shorter session:** the provider-side test's GAWE session lasts 5 seconds instead of
      60, the same check in less time.
    - **Test browser:** it keeps Keycloak's `Secure` cookies over http://localhost, as
      browsers do for localhost; httpx alone doesn't.
    - **Keycloak's admin API** needs the optional `kc-admin-api` scope, which only
      `gawe-live-admin` has.
    - **In-process API:** the live tests run the API in the test process and play the browser
      over HTTP. The Next.js callback route is covered by S5's tests, not driven live.
  - **Not done:** the optional Okta check, which needs the owner's org. `okta` stays
    provisional.
  - **Verification:**
    - **Live:** 5/5 against Keycloak 26.8.2.
    - **`oidc-dev` on a throwaway database:** refused at 0013 with nothing written; ran at
      head with the seed; a second run changed nothing; the provider file loads.
    - **`make check`:** 4017 passed, 195 skipped (the 5 live tests skip without
      `GAWE_OIDC_LIVE`).
    - **Postgres:** 242; check-docs 343/0.
    - **Benchmarks:** scripted 38 identical to M31's records; integrity 23; undo 4; replay 9;
      record-changes 18; demo 26.
    - **The dev database** stayed at 0012, with no leftover schemas or throwaway databases.
      Keycloak was stopped afterwards.
- S7: committed on 2026-12-03. Afterwards, two follow-ups: the docs say the realm's test secrets
  are public fixtures kept local only by the 127.0.0.1 mapping, and Postgres is published on
  127.0.0.1 only. Merged to main.
  - **Docs:**
    - `docs/api.md`: authentication rewritten for both modes; the auth routes; what services
      may call (marked *service* in the endpoint table); `sign_in_refused`; the stream's
      `signed_out` end; refused finishes in the failed sign-in limit.
    - `docs/threat-model.md`: T12 rewritten (token mode for development and the demo only); new
      T55 (forged or confused tokens), T56 (login CSRF and mix-up), T57 (linking by email), T58
      (stolen and revoked sessions), T59 (service identities), each naming its tests; a trust
      boundary for the provider; assumptions and "not covered yet" updated.
    - `docs/oidc.md`, new: how it works, Keycloak with `make oidc-dev`, any other provider, the
      operator commands, scripts and the machine-token profile table, disabling someone
      (with S6's Keycloak result), limits.
    - The README's sign-in section and layout; the roadmap's M32 row, Pilot-ready line and
      known limits; the design's status and a note that `keycloak` was confirmed.
  - **Negative matrix**, each case on a copy of the working tree after a passing control (248
    Python tests, the UI's callback tests), with the Postgres tests running (log:
    `bench-results/m32-s7-negative.txt`):

    | Mutation | Caught by |
    |---|---|
    | audience check removed | `test_an_extra_untrusted_audience_is_refused` |
    | HMAC allowed | `test_hmac_with_the_public_key_is_refused`, the discovery tests refusing HMAC-only providers |
    | `iat` dropped from the required claims | **not caught**: GAWE's own time check still refuses a token without `iat`, so no test fails |
    | `iat` not required at all (both checks removed) | `test_each_required_claim_missing_is_refused[iat]` |
    | nonce check removed | `test_the_wrong_nonce_is_refused`, the API's bad ID-token cases |
    | `email_verified` check removed | `test_unverified_or_missing_email_is_refused`, the API's unverified cases |
    | conditional `status = 'invited'` dropped | a disabled invite, a second subject, an active person not linked by email, the disable races |
    | UI state check removed | `a mismatched state stops before the API is called` |
    | RFC 9207 check removed | `test_iss_missing_where_advertised_or_wrong_is_refused_before_the_exchange` |
    | single use removed | `test_a_replayed_state_is_refused`, `test_two_parallel_finishes_with_one_state_exactly_one_wins` |
    | services allowed to approve | `test_every_route_is_classified`, `test_a_service_is_refused_every_route_not_on_its_list` |
    | service ownership filter removed | `test_the_list_is_filtered_before_the_limit`, `test_two_services_see_only_their_own_runs` |
    | admin override applied to services | `test_the_service_check_comes_before_the_admin_override` |
    | stream recheck removed | the stream tests, unit and Postgres |
    | stream's fail-closed path removed | `test_a_stream_fails_closed_when_the_recheck_errors_or_hangs` (both) |
    | step-2 re-read accepting a different subject | `test_two_subjects_racing_for_one_invite`, a second subject, a disabled invite |
    | D6's `iat` window on machine tokens | `test_a_token_issued_50_minutes_ago_with_10_left_is_accepted` |
    | disabled users still signing in | `test_disable_committing_first_stops_a_waiting_sign_in[ordinary]` |

  - **Settled here:**
    - **The `iat` miss is a second guard, not a gap.** The design's mutation removes `iat` from
      PyJWT's required list only; `check_times` then refuses the token on the same code. A
      stricter case removes both and is caught. Both are recorded.
    - **Stream tests no longer hang when broken.** Under the recheck mutations the first run
      hung instead of failing. `tests/api/test_http_services.py`'s two recheck tests and
      `tests/contract/test_oidc_api_postgres.py`'s app now give streams a deadline (5 and 10
      seconds), so a broken recheck fails by name. No assertion changed.
    - **The matrix** has a 2-minute limit per case; on a hang it names the stuck test and drops
      only the test schemas that run created. It runs on a copy of the working tree, not HEAD.
  - **Verification:**
    - `make check` 4017 passed, 195 skipped; check-docs 407/0.
    - `make test-integration` 242 passed; live 5/5 against Keycloak 26.8.2 (record:
      `bench-results/m32-s7-live-record.json`).
    - **Benchmarks:** scripted 38 identical to M31's records; integrity 23; undo 4; replay 9;
      record-changes 18; demo 26.
    - The UI and the schema are unchanged in S7.
    - **The dev database** stayed at 0012 throughout, with no leftover test schemas. Keycloak was
      stopped afterwards.
  - **Not done:** the optional Okta check (the owner's org); `okta` stays provisional.
