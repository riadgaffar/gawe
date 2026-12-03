# M32 design: OIDC sign-in

Status: **Approved 2026-12-03** (revision 3: D1–D9 as drafted, PyJWT in D6, no forced
re-authentication, tenant keys on `user_roles`). Built in S1–S7 of
[m32-plan.md](m32-plan.md), which records what was settled during the build and the results. No
paid model runs are needed. Live tests need a Keycloak container, which `docker compose` starts; an Okta Integrator
Free org is optional.

## 1. Purpose and boundaries

People sign in to GAWE with tokens printed by `make dev-tokens`. A token never expires, its
roles come from a file, and nobody outside the operator can be given one safely. That rules out
letting a company try GAWE with its own people.

M32 lets people sign in through a standard OpenID Connect provider, and lets scripts call the API
with the provider's client-credentials tokens where the provider issues tokens GAWE can check
(D7). Each provider is set up by its issuer URL, client ID and secret. Roles stay in GAWE's
database, where approvals already look for them.

There is no design partner. The point is that a company can try GAWE with its own accounts, and
that the owner can test the whole path locally against Keycloak.

**Agreed in Phase 0 (2026-12-02):**
1. One sign-in mode per deployment, `GAWE_AUTH=tokens|oidc`, tokens by default.
2. An operator command names a tenant's first admin. Governed role changes are M33.
3. Invite-only. An invite is linked to the provider's user on first sign-in, only if the provider
   says the email is verified; after that, matching is by the provider's user ID. Unknown people
   are refused.
4. Keycloak is required for tests; an Okta Integrator Free org is an optional check.
5. The roadmap no longer says OIDC waits for a design partner.

**In scope:**
- sign-in for people through the authorization code flow with PKCE, and GAWE sessions;
- client-credentials tokens for scripts, for the access-token profiles in D7;
- roles read from the database through a small role resolver;
- invites, linking, disabling, and the first admin, by operator command;
- sign-out, short sessions, and revoking open event streams;
- the UI's sign-in page;
- Keycloak in `docker compose` with a test realm.

**Out of scope, each with a known place to add it later:**
- SAML (a broker such as Keycloak can turn it into OIDC);
- SCIM (writes the same users table);
- refresh tokens (GAWE asks for none; a person signs in again through the provider);
- opaque access tokens and token introspection (D7);
- roles from the provider's groups (a second role resolver);
- more than one trusted issuer per tenant (the provider file already takes a list);
- step-up MFA for high-risk approvals;
- role changes by admins in the UI (M33);
- connector credentials, which stay the operator's job;
- hosted, multi-company sign-up.

## 2. What exists

- **One identity check guards every route** (`identity` in `gawe/api/app.py`): it checks the
  failure throttle, authenticates the Bearer token and returns an `Identity` (tenant, user,
  roles). `create_app` takes a `TokenAuthenticator`; nothing else knows how sign-in works.
- **Run access is tenant-wide.** `_own_run` in `gawe/api/service.py` checks only the tenant, so
  any member can read any run, its audit, trace and events. `list_runs` lists the whole tenant.
  Cancel and undo need the run's starter or `admin` (`_require_owner_or_admin`).
- **The database has the identity tables already** (`0001_init.sql`): `tenants`, `users`
  (unique by tenant and email, case-sensitive), `roles` (unique by tenant and name) and
  `user_roles`. `user_roles` doesn't check that the user and role share a tenant. Only the seed
  scripts write these tables, and no code reads them: roles come from the token file.
- **`users.id` is GAWE's own ID.** Runs, approvals, reviews and settings versions refer to it, so
  a user row is never deleted. `users` is also unique on (tenant, id), which composite foreign
  keys can use.
- **Approvals check roles live** (`approver_role in who.roles`, and never the requester). Policy
  uses `run.roles`, the requester's roles copied at the start of a run. Both stay as they are.
- **The app's database role** (`gawe_app`, M14) can read every table and write only what the
  engine needs. It can't delete rows. The schema test checks every grant.
- **The UI signs in on its server.** An httpOnly cookie (8 hours) holds the token; the Next.js
  server sends it as a Bearer header, including on the event stream.
- **The event stream** (`/v1/runs/{id}/events`) authenticates once, then polls every second for
  up to an hour, with a keepalive every 15 seconds. It never checks the caller again.
- **The failure throttle** counts failed sign-ins per address. Behind the UI everyone shares one
  address (T12).
- **The memory store** has no users tables. The demo and benchmarks use it, or build `Identity`
  directly.
- **Libraries:** `cryptography` (anchor extra) and `httpx` (api extra). No JWT library.

## 3. Decisions for the owner

### D1. Who talks to the provider, and how a sign-in is bound

| Option | Assessment |
|---|---|
| **A. The API (recommended)** | The API runs the authorization code flow: it creates the sign-in request, exchanges the code, checks the ID token and links the user. It answers with a GAWE session token, which the UI keeps in its existing cookie. Every check lives in one Python place, under the same tests as the rest of the API. The UI redirects, checks its state cookie and passes the response along |
| B. The Next.js server | A Next.js auth library does the flow and keeps the provider's tokens. The API then checks provider tokens on every call. Two languages check tokens, and the UI holds provider tokens |

**Each sign-in request is bound** to one provider, and through it to one issuer, tenant, client
ID and redirect address. The API stores the request (D5) with:
- its provider name, issuer, tenant, client ID and exact redirect address;
- `state` (stored only as a hash);
- a `nonce` (stored as a hash);
- a PKCE verifier (stored as is, because the code exchange needs it);
- a ten-minute expiry, and whether it was used.

PKCE uses S256 only. GAWE always sends a code challenge and a nonce. At startup a provider whose
discovery document lists `code_challenge_methods_supported` without `S256` is refused.

**The flow, with A:**
1. The UI server calls `POST /v1/auth/oidc/start` with the provider's name. The API stores the
   request and returns the provider's authorization URL.
2. The UI sets a short httpOnly, `SameSite=Lax` cookie holding the state and the provider name,
   and redirects the browser.
3. The provider sends the browser to that provider's own callback,
   `/auth/callback/{provider}`. The UI checks that the provider in the path and the state match
   its cookie, deletes the cookie, and calls `POST /v1/auth/oidc/finish` with the provider name
   from the path, the code, the state, and `iss` if the response carried one.
4. The API **uses the request once, atomically**: one `UPDATE ... SET used_at = now()` matching
   the state hash and the provider, unused and unexpired, returning the stored request. Zero rows
   means refused: a replay, an expired request or a provider mismatch all look the same.
5. It exchanges the code at the stored provider's token endpoint, with the stored redirect
   address, the PKCE verifier and the client secret.
6. It checks the ID token (D6) against the stored issuer, client ID and nonce, links or finds the
   user (D5), and returns a session token and its expiry.

**Mix-up defence.** One deployment can serve several tenants, each with its own provider, so a
response from one provider must never be redeemed against another. RFC 9700 makes a defence
mandatory once a client talks to more than one authorization server. GAWE uses two:
- **Issuer in the response (RFC 9207).** If the provider's discovery document says
  `authorization_response_iss_parameter_supported: true`, the response must carry `iss`, and it
  must equal the stored issuer, or the sign-in stops before the code is sent anywhere. A response
  carrying `iss` from a provider that doesn't advertise it is checked the same way.
- **One callback address per provider,** registered with that provider alone and matched exactly.
  This covers providers without RFC 9207. GAWE registers separately with each provider anyway, so
  RFC 9700's caveat (it can't work when a client registers only once) doesn't apply.

The ID token's `iss` is checked as well (D6), but only after the code exchange. It confirms the
result; it is not the defence.

**How the UI/API split keeps this:** the browser only ever reaches the UI, so the UI binds state
to the browser (the cookie) and the path to the provider. The API binds state to the provider,
issuer, client and redirect address (the stored request). The API trusts nothing from the UI
except the provider name, which must match the request it stored. A UI that skipped its cookie
check would still not let a code reach the wrong provider. It would only lose the browser
binding, and the negative matrix covers that.

### D2. Sessions and open streams

| Option | Assessment |
|---|---|
| **A. A session row in the database (recommended)** | A random 256-bit token, stored only as its SHA-256 hash, with the tenant, user, created, last used, expiry and revoked time. Sign-out revokes it; disabling a user revokes all of theirs. Same shape as today's tokens, so the UI and API change little |
| B. A signed token the API issues and doesn't store | Nothing to look up, but sign-out and disabling can't take effect until it expires |

**Lifetimes:** one hour absolute, 30 minutes idle, both settings. The cookie's lifetime follows
the session's.

**Telling tokens apart.** A GAWE session token is `gs_` followed by 43 base64url characters
(256 random bits). In OIDC mode the identity check sorts every Bearer value before anything
else:
- the `gs_` prefix: the session store, below;
- three dot-separated parts: a provider's machine token (D7);
- anything else: 401, with nothing looked up.

Token mode doesn't change.

**Every request checks, in one query:**
- the session isn't revoked;
- it's before the absolute expiry;
- the last use is within the idle limit;
- the user is active and a person.

So `disable` stops new requests at once, whether or not session revocation won any race (D5).
`last_used_at` is written at most once a minute per session, so the idle limit can end up to a
minute early, never late.

**Activity:** any request counts, including opening or reopening a stream. A stream that is
already open does not count: a tab left open doesn't keep a session alive.

**Open streams.** For sessions and script tokens, the stream loop checks the caller again **every
5 seconds**, with the same query, minus the last-used write. It also compares the clock with the
caller's end time (session expiry or token `exp`) before sending each batch. Once a check fails
or the end time has passed, it sends no further application events: only a final `event: end`
with status `signed_out`. **It fails closed:** a recheck that errors or takes longer than 2
seconds ends the stream the same way.

| What happens | When an open stream stops |
|---|---|
| Sign-out | Within 6 seconds (the 5-second check plus one 1-second poll) |
| `disable` by the operator | Within 6 seconds |
| Absolute expiry | No events after expiry is detected, which is within one poll (about 1 second) of it |
| Idle expiry | Within 6 seconds of the idle limit, counted from the last request in any tab |
| A script's token expires | No events after `exp` is detected, within about 1 second |
| A script's service user is disabled | Within 6 seconds |

Up to those bounds, events can still be sent after revocation or expiry. The UI's stream route passes the end
event along. When the browser reconnects, it gets 401, and the page sends the person to sign in.
Token mode keeps today's behaviour.

### D3. Which store OIDC needs

| Option | Assessment |
|---|---|
| **A. Postgres only (recommended)** | `GAWE_AUTH=oidc` refuses to start on `GAWE_STORE=memory`. Sessions, invites and links have to survive a restart and be shared between workers. The demo and benchmarks keep token mode and memory |
| B. In-memory versions of the new tables too | More code, and a sign-in mode whose users vanish at restart isn't worth testing |

### D4. Providers and tenants

| Option | Assessment |
|---|---|
| **A. A provider file the operator writes (recommended)** | `GAWE_OIDC_PROVIDERS` names a JSON file: for each provider, a name shown on the sign-in page, its issuer, client ID, the *name* of the environment variable holding the secret, its callback address, the tenant it signs people in to, any extra trusted ID-token audiences (normally none), and its machine-token profile and API audience (D7), or none. The issuer decides the tenant. One issuer per tenant for now; the file takes a list |
| B. A providers table, edited through the API | Turns the client secret into data GAWE stores, and changing it becomes a governed action. It belongs with M33 or later |

The issuer decides the tenant because every provider sends it and GAWE checks it anyway. A
tenant claim would be in a different place in every provider. At startup GAWE:
- reads each discovery document;
- refuses one whose `issuer` doesn't match the configured issuer exactly;
- refuses two providers sharing an issuer, a callback address or a tenant;
- refuses a callback address whose last path segment isn't the provider's name.

### D5. Users, invites, linking and the database

**Migration 0014.** It first checks for, and refuses with a list:
- two users in one tenant whose emails differ only by case;
- `user_roles` rows joining a user and a role from different tenants.

Then:
- **`users`** gets `kind` (`person` or `service`) and `status` (`invited`, `active` or
  `disabled`); existing rows become active people.
  - A person must have an email; a service's email is `NULL`, enforced by a check. Postgres
    treats NULLs as distinct in a unique index, so any number of services fit in a tenant.
  - Unique on (tenant, id, kind), for the foreign keys below.
  - **Email uniqueness becomes case-insensitive:** the old unique constraint on (tenant, email)
    is replaced by a unique index on (tenant, `lower(email)`), which applies to every non-null
    address. Every lookup uses the same expression, so the index and the lookup can't disagree.
- **`roles`** becomes unique on (tenant, id).
- **`user_roles`** gets the tenant, filled from the user, with foreign keys on (tenant, user) and
  (tenant, role). A role from another tenant can no longer be attached. `scripts/seed_dev.sql`
  and the demo's `seed-sql` write the tenant.
- **`user_identities`** holds issuer, subject (the provider's user ID), tenant, user, kind,
  client ID (services only) and when linked.
  - The key is (issuer, subject), and the user is unique: one sign-in per user.
  - Foreign key on (tenant, user, kind) to `users`, so an identity can't point into another
    tenant or disagree about kind.
  - A check that services have a client ID and people don't.
- **`oidc_sign_ins`** holds D1's requests, keyed by state hash, with a foreign key to the tenant.
- **`sessions`** holds token hash, tenant, user, kind (people only, by check), created, last used,
  expiry and revoked time, with a foreign key on (tenant, user, kind).

**Grants.** The app role gets the narrowest new grants:
- INSERT on `user_identities`, `oidc_sign_ins` and `sessions`;
- UPDATE on `users (status)` only;
- UPDATE on `oidc_sign_ins (used_at)` and `sessions (last_used_at, revoked_at)`.

No DELETE: used requests and old sessions are marked, not removed. An operator command prunes
them. Every other write to these tables is the operator's.

**Operator commands**, run with the owner's database login like `make seed`:
`python -m gawe.admin invite`, `link`, `disable`, `enable`, `roles`, `add-service`, `sessions`,
`prune`. `invite --role admin` names a tenant's first admin (Phase 0, answer 2). Until M33 the
operator sends every invite, since inviting someone with a role is a role change. Each command
prints the database and tenant it will change, and asks before writing.

**Linking on first sign-in.** All of these must hold, or the sign-in is refused:
- the ID token passed D6 for the tenant's issuer;
- no user is linked to this issuer and subject yet;
- an *invited* person in that tenant has the token's email (by `lower(email)`);
- the token says `email_verified: true`.

**In one transaction (READ COMMITTED):**
1. Lock the invited user: `SELECT ... FOR UPDATE` by tenant, `lower(email)` and kind `person`.
2. Move them from invited to active: `UPDATE users SET status = 'active' WHERE id = ... AND
   status = 'invited'`. If no row changes, someone got there first while this sign-in waited on
   the lock. GAWE looks up (issuer, subject) again. If it now names this same person, and they
   are active, it carries on as an ordinary sign-in, below. Otherwise (they were disabled, or a
   different subject linked the invite) the sign-in is refused.
3. Insert the identity. A unique violation rolls everything back. This only happens when two
   attempts didn't meet on the lock:
   - on (issuer, subject): GAWE retries once as an ordinary sign-in;
   - on the user: another subject claimed the invite. Refused.
4. Insert the session.

**An ordinary sign-in** finds the identity by (issuer, subject). It locks the user `FOR SHARE`,
requiring status `active`, and inserts the session in the same transaction.

**`disable`** updates the user's status, which takes the row lock, and revokes their sessions,
in one transaction. Because linking and sign-in lock the same row, the two run one after the
other:
- If `disable` commits first, the waiting sign-in re-reads the row, sees `disabled` and stops.
  Postgres re-checks the condition against the newest row after a lock wait.
- If the sign-in commits first, `disable` then revokes the new session too.

The per-request check in D2 makes this belt and braces: a session for a disabled user never
authenticates.

`link --subject` links by the provider's user ID directly, with no email. This is for providers
that don't send `email_verified`, as Entra may not by default; the build checks.

### D6. Checking ID tokens

| Option | Assessment |
|---|---|
| **A. PyJWT, with the flow written in GAWE (chosen)** | PyJWT checks signatures and registered claims, and fetches keys, using `cryptography`, which is already here. GAWE writes discovery, the authorization URL, PKCE, the code exchange, the RFC 9207 check, the key cache and the D7 profiles: a few hundred lines of protocol code that GAWE then owns, including following spec errata and security fixes |
| B. Authlib | Ships an OIDC client, PKCE and RFC 9068 claim checks, so less protocol code to own. Larger, with defaults GAWE would have to pin and override where they're looser than this design (for example, its RFC 9068 check accepts a token with no `typ`) |

Either can be held to the same required behaviour: the negative tests below run against GAWE's
public functions, not the library. **The owner chose A** (2026-12-03): the profiles in D7 are
GAWE-specific whichever library is used, and A keeps every check visible. The cost is the
protocol code GAWE now maintains.

**The ID-token profile.** Following OpenID Connect Core 1.0 with errata set 2, §2 and §3.1.3.7.
A token is refused unless all of these hold:
- **Header:**
  - `alg` is one of RS256, PS256 or ES256, and listed in the provider's
    `id_token_signing_alg_values_supported`. Never `none` or an HMAC algorithm.
  - `typ`, if present, is `JWT`. An `at+jwt` token is never an ID token.
  - `kid` names a key in the issuer's key set.
- **Signature:** always checked, even though the token comes straight from the token endpoint.
- **Required claims, which must be present:** `iss`, `sub`, `aud`, `exp`, `iat` and `nonce`. A
  missing claim is an error in itself. PyJWT checks `exp`, `iat` and `nbf` only when they're
  present, so all six required claims go in its `require` option. `nbf` stays optional and is
  checked only when present. GAWE checks every value itself too.
- **`iss`** equals the stored issuer exactly.
- **`sub`** is a non-empty string of at most 255 characters.
- **`aud`** contains the client ID. Any other audience must be in the provider's trusted list,
  normally empty.
- **`azp`**, if present, equals the client ID. It isn't required, and its absence is never a
  reason to refuse. Errata set 2 makes `azp` optional and tells clients to ignore it outside
  extensions. GAWE keeps the optional equality check from §3.1.3.7 and drops the older rule tying
  `azp` to multiple audiences.
- **`exp`** is in the future and **`nbf`**, if present, in the past, with 60 seconds of allowed
  clock difference.
- **`iat`** is no more than 60 seconds in the future and no more than 10 minutes in the past.
  The spec leaves this range to the client.
- **`nonce`:** GAWE hashes the received nonce and compares that with the stored hash (D1 keeps
  only the hash). The request is single-use, so a nonce can't be replayed.

`email` and `email_verified` are read only for linking (D5). `auth_time` isn't required, because
GAWE sends no `max_age`.

**Keys:** the issuer's key set is cached. An unknown `kid` fetches it again, at most once a
minute per provider. Keys come only from the `jwks_uri` in the issuer's own discovery document.

### D7. Scripts, service identities and machine tokens

**Human sign-in and machine tokens are separate.** Every OIDC provider supports human sign-in.
Not every provider issues client-credentials access tokens that an outside API can check: some
don't offer the grant, some issue opaque tokens, and claim names differ.

So each provider declares a **machine-token profile**, or none. With none, scripts can't use that
provider. The profiles:

**Access-token timing differs from ID tokens.** `exp` is required and must be in the future;
`iat` is required and must be no more than 60 seconds in the future; `nbf`, if present, must be
in the past. There's no age limit: a token with a one-hour `exp` works for its whole hour. D6's
ten-minute `iat` window is for ID tokens only, which are used once, at sign-in.

| Profile | For | Must hold, in addition to the signature, algorithm, key, issuer and timing rules |
|---|---|---|
| `rfc9068` | Providers that issue RFC 9068 tokens | Header `typ` is `at+jwt` or `application/at+jwt`. Present: `iss`, `exp`, `aud`, `sub`, `client_id`, `iat`, `jti`. `aud` contains the API audience |
| `keycloak` | Keycloak service accounts | Header `typ` is `JWT`. The payload's `typ` claim is `Bearer`, never `ID`. `azp` is the registered client ID. `aud` contains the API audience. `sub` is the service account's user ID |
| `entra` | Entra ID v2 app-only tokens | Header `typ` is `JWT`. `ver` is `2.0`. `aud` is the API's client ID. `idtyp` is `app`. No `scp` claim, since only user tokens have it. `azp` is the registered client ID |
| `okta` | Okta *custom* authorization servers only | The issuer's path is `/oauth2/{id}`. The org authorization server is refused, because Okta says its tokens aren't for other resource servers. `aud` is the API audience, plus the client and subject rules from the build check |

**The `keycloak` and `okta` profiles are provisional.** They rest on claims not confirmed in
vendor docs. The build confirms them against a real token before they ship. (Build, S6:
`keycloak` was confirmed against Keycloak 26.8.2's tokens; `okta` stays provisional until checked
against a real Okta org.) A profile that fails
that check ships as unsupported rather than guessed. Google is human sign-in only: it doesn't offer client
credentials to an OIDC client.

**Unsupported formats.** GAWE session tokens are recognised by their prefix and go to the session
store (D2); the rules here apply only to the rest. Among those, a value that isn't a three-part
signed JWT, or that is encrypted, is refused as invalid credentials. There's no introspection in M32. An ID token sent as a Bearer
token is refused: its audience is the UI's client, never the API audience, and the profiles
reject its type.

**What makes a token an accepted service identity.** All of these:
- it passes its provider's profile;
- its (issuer, subject) is registered in `user_identities` with kind `service`, by the
  operator's `add-service`;
- its client ID (`client_id` or `azp`, per profile) equals the registered client ID;
- the service user is active.

**The registration decides, not the token's type.** Most type markers say only "access token,
not ID token": Keycloak's payload `typ: Bearer` and RFC 9068's `at+jwt` are the same for a
person's access token as for a script's. Only Entra marks app-only tokens (`idtyp: app`, and no
`scp`). So where a provider has no app-only marker, what accepts a token is the registered
service subject plus a matching client ID. A person's token fails there: a person's (issuer,
subject) is registered with kind `person`, and an identity has exactly one kind. The type markers
still reject ID tokens, and Entra's marker rejects user tokens earlier.

**What a service may do: allowed routes, then ownership.**
1. **Routes:** a list in the identity check. A service may:
   - start runs;
   - list, read and cancel runs;
   - stream run events;
   - call `/v1/me` and `/v1/tools`.

   Every other route is refused with 403, and a new route is refused until someone adds it.
2. **Ownership:** on those routes, a service sees only **runs it started**.
   - Reading, cancelling or streaming another user's run, in the same tenant or not, answers
     404, the same as a run that doesn't exist.
   - The run list is filtered in the store's query (by tenant and starter) before the limit
     applies, so the page size stays honest.
   - The stream checks ownership on every poll, as it already checks the tenant.
3. **No admin override:** `_require_owner_or_admin` checks the caller's kind first. A service
   holding `admin` in the database still can't cancel a run it didn't start.

People keep today's tenant-wide reading. Narrowing that is out of scope.

### D8. The UI

- In OIDC mode the sign-in page shows one button per provider (names from
  `GET /v1/auth/providers`, which needs no sign-in). The token box shows only in token mode.
- `/auth/callback/{provider}` checks the state cookie and the provider (D1), finishes the sign-in,
  sets the session cookie and goes to `/runs`.
- The stream route passes the `signed_out` end event along. The page sends the person to sign in
  when a reconnect gets 401.
- Sign-out revokes the GAWE session and clears the cookie. It doesn't sign the person out of
  their provider, which would sign them out of their other apps too; the page says so.
- The demo is unchanged (token mode).

### D9. Trying it

- **Keycloak** in `docker-compose.yml` under an `oidc` profile, so `docker compose up` alone is
  unchanged. A realm file in the repo with:
  - two people (a case manager and a legal reviewer);
  - two script clients, so one can be shown not to see the other's runs;
  - the UI's client;
  - test passwords that only work against this local realm.
- **`make oidc-dev`** starts Keycloak, writes the provider file, prints the settings to add to
  `.env` (it never edits `.env`), and runs the invite and `add-service` commands.
- **docs/oidc.md:** using Keycloak, then setting up any other provider, with a table of which
  machine-token profile each supports. Okta Integrator Free is the worked example (optional).
- **Live tests** with `GAWE_OIDC_LIVE=1` run against the Keycloak container:
  - a full sign-in, and approval by the second person;
  - a script run, and the second script refused the first one's run;
  - sign-out ending an open stream;
  - a GAWE `disable` refusing the next request and ending an open stream;
  - **provider-side disable:** sign in, disable the person in Keycloak while their Keycloak
    session is still alive, let the GAWE session expire (a 60-second session for the test), then
    try to sign in again through that session. The test records whether Keycloak refuses. The
    limits in section 6 say what GAWE promises either way.

## 4. What changes, if approved

- **Core API:**
  - an `Authenticator` interface (`TokenAuthenticator` and `OidcAuthenticator`);
  - `Identity` gains `kind` and an end time (session expiry or token `exp`);
  - a `RoleResolver` (database, joining roles by tenant);
  - the service route list and ownership checks (D7);
  - the stream's 5-second recheck (D2);
  - the auth routes (`/v1/auth/providers`, `/oidc/start`, `/oidc/finish`, `/signout`).
- **Stores:** the run list filtered by starter (Postgres and memory).
- **Database:** migration 0014 with its checks and grants (D5).
- **Operator:** `python -m gawe.admin` (D5).
- **UI:** the sign-in page, `/auth/callback/{provider}`, the cookies, sign-out, and stream end
  handling.
- **Config:** `GAWE_AUTH`, `GAWE_OIDC_PROVIDERS`, `GAWE_SESSION_SECONDS` (3600),
  `GAWE_SESSION_IDLE_SECONDS` (1800).
- **Dependency:** `PyJWT[crypto]` in the api extra (D6).
- **Docs:**
  - API (authentication rewritten);
  - threat model (T12 rewritten for token mode as development only);
  - docs/oidc.md, README, the roadmap row and the Pilot-ready line;
  - new threat-model rows: forged or confused tokens; login CSRF and mix-up; linking by email;
    stolen and revoked sessions; service identities.

**Tests:**

- **ID tokens**, against an issuer built in the test, which has its own keys and serves its key
  set through `httpx`'s mock transport.
  - Each refused: a bad signature; `alg: none`; HMAC signed with the public key; an unknown
    `kid`; header `typ` `at+jwt`.
  - **Missing claims**, each refused: no `iss`, no `sub`, no `aud`, no `exp`, no `iat`, no
    `nonce`.
  - **Wrong values**, each refused:
    - the wrong issuer;
    - an audience without the client;
    - an extra untrusted audience;
    - `azp` naming another client;
    - expired;
    - `nbf` in the future;
    - `iat` too far in the future or past;
    - the wrong nonce;
    - an empty `sub`.
  - **Accepted:** `azp` absent; an extra *trusted* audience.
- **Dispatch:** a `gs_` value goes only to the session store; a three-part value only to the
  profiles; anything else is refused with no lookup.
- **Machine tokens**, per profile:
  - a token issued 50 minutes ago with 10 minutes left: accepted; `iat` in the future, or `exp`
    missing: refused;
  - the required type marker and claims missing;
  - a person's access token for the API audience: refused by Entra's marker, and in Keycloak
    and RFC 9068 by the missing service registration;
  - an ID token as a Bearer token;
  - an RFC 9068 token presented as an ID token, and the reverse;
  - a registered subject with the wrong client ID;
  - an opaque token;
  - an Okta org-server issuer.
- **Sign-in flow:**
  - a replayed state;
  - an expired request;
  - a provider name that doesn't match the request;
  - `iss` missing where advertised, and `iss` wrong;
  - the UI's state cookie missing or mismatched;
  - two parallel finishes with one state (exactly one wins);
  - the token request carrying the stored redirect address and verifier;
  - no S256 at startup.
- **Linking:**
  - an invited match with a different case;
  - unverified email;
  - a disabled user;
  - an email in another tenant;
  - a second subject for the same user;
  - nobody invited.
- **Concurrency (Postgres):**
  - two parallel first sign-ins by one person that meet on the lock: one link, and both get
    sessions, the second through the re-read in step 2;
  - two subjects racing for one invite: one wins;
  - `disable` racing a first sign-in, and an ordinary sign-in, in both orders: never an active
    user with a working session after `disable` commits.
- **Sessions and streams:**
  - expiry and idle expiry;
  - sign-out;
  - disabling revoking every session;
  - a stream ending within 6 seconds of sign-out and `disable`;
  - a stream sending nothing after absolute expiry or a script token's `exp`;
  - a stream ending when the recheck errors or hangs;
  - a stream ending on idle even while open;
  - another tab's request keeping it alive.
- **Services**, with two services and a person in one tenant:
  - each service gets 404 reading, cancelling and streaming the others' runs;
  - the list shows only its own runs, with the limit applied after filtering;
  - a service with `admin` still refused another's cancel;
  - every route not on the list refused, checked by walking the app's routes, so a new route
    fails the test until it is classified.
- **Services without email:** both realm scripts registered with `NULL` email in one tenant; a
  person with `NULL` email refused by the check.
- **Migration:** refusal on emails that differ only by case; refusal on cross-tenant
  `user_roles`; the new foreign keys refusing a cross-tenant identity, session or role.
- **Postgres and schema:** the grants; no DELETE; the uniqueness rules.
- **Negative matrix**, each mutation must be caught:
  - audience check removed;
  - HMAC allowed;
  - `iat` dropped from the required claims;
  - nonce check removed;
  - the `email_verified` check removed;
  - the conditional `status = 'invited'` dropped;
  - the UI state check removed;
  - the RFC 9207 check removed;
  - the sign-in request's single use removed;
  - services allowed to approve;
  - the service ownership filter removed;
  - the admin override applied to services;
  - the stream recheck removed;
  - the stream's fail-closed path removed;
  - the step-2 re-read accepting a different subject;
  - D6's ten-minute `iat` window applied to machine tokens;
  - disabled users still signing in.

## 5. Expected changes to existing numbers

None. Token mode is the default and unchanged, and the benchmarks build `Identity` directly.
People keep tenant-wide reading, so no existing route answers differently in token mode. Every
benchmark group and the demo should stay identical; anything that moves is reported first.

## 6. Limits

- **Invites and roles** change only by operator command until M33.
- **One trusted provider** per tenant.
- **Disabling in GAWE** is the guarantee. `disable` stops new requests at once and open streams
  within 6 seconds.
- **Disabling at the provider** depends on the provider. GAWE's session still ends within an
  hour. After that, GAWE sends the person back through the provider, which signs them in
  silently if it allows (GAWE doesn't force a fresh sign-in; the owner chose this on
  2026-12-03). Whether a disabled person with a still-live provider session gets through is the
  provider's behaviour, not GAWE's. The live test records Keycloak's answer, and docs/oidc.md says to disable people in
  GAWE as well when it matters.
- **The idle limit** can end a session up to a minute early.
- **Revoked streams** may still send events for up to 6 seconds, and expired ones for about a
  second.
- **Sign-out** ends the GAWE session only.
- **Machine tokens** work only with providers that have a D7 profile; Google has none. Opaque
  tokens and introspection aren't supported.
- **Email matching** uses Postgres `lower()`. Two addresses that differ in a way `lower()`
  doesn't fold are treated as different people.
- **The failure throttle** still counts per address behind the UI. Password guessing moves to the
  provider, but bad session or script tokens still count against the UI's address.
- **Entra** may need linking by subject instead of email (D5).
- **Not included:** SAML, SCIM, refresh tokens, group roles or step-up MFA (section 1).

## 7. Approval

Approved by the owner on 2026-12-03, after two rounds of review:
- D1–D9 as drafted;
- PyJWT (D6);
- one-hour GAWE sessions, with silent sign-in through the provider where it allows, and no
  forced fresh authentication;
- the name M32;
- migration 0014, including its checks and the tenant-consistent `user_roles` keys;
- the auth routes;
- no paid runs.

The build plan is in `docs/m32-plan.md`, for a separate approval.
