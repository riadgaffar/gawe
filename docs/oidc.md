# Signing in with OIDC (M32)

GAWE has two sign-in modes, one per deployment:

- **Token mode** (`GAWE_AUTH=tokens`, the default): static tokens from a file. For development
  and the demo only.
- **OIDC mode** (`GAWE_AUTH=oidc`): people sign in through an OpenID Connect provider, and
  scripts send the provider's client-credentials tokens. Use this for real people.

The design is [m32-design.md](m32-design.md); the API side is in [api.md](api.md#authentication)
and the threats in [threat-model.md](threat-model.md) (T12, T55–T59).

## How it works

1. The sign-in page lists the providers. A person picks one; the API stores a sign-in request
   (ten minutes, bound to that provider) and sends the browser to the provider with PKCE.
2. The provider sends the browser back to `/auth/callback/{provider}`. The UI checks its own
   state cookie; the API uses the request once, checks `iss`, exchanges the code and checks the
   ID token.
3. The first time, GAWE links the provider's user to an **invite** by verified email. After that
   it finds them by the provider's issuer and subject. Nobody signs in without an invite.
4. The API returns a GAWE session (one hour, 30 minutes idle). Roles come from GAWE's database,
   not from the provider.

Signing out of GAWE leaves the provider's own session open; see [Signing out](#signing-out).

## Trying it with Keycloak

The repo has a Keycloak realm for local testing (`keycloak/gawe-realm.json`). Its passwords and
client secrets are public test fixtures. They work wherever the realm is imported; what keeps
them local is that `docker-compose.yml` publishes Keycloak on 127.0.0.1 only. Never import the
realm into a shared or reachable Keycloak. See [keycloak/README.md](../keycloak/README.md).

Run these in the repo's folder, with its virtual environment active.

**1. Database.** Start Postgres, bring it to the latest migration, add the dev people, and set the
password of the limited role the API connects as:

```bash
make up
```

```bash
make migrate
```

```bash
make seed
```

```bash
make app-role
```

Skip `make app-role` and `make api` fails with `password authentication failed for user
"gawe_app"`. Run it again after recreating the database.

**2. Keycloak, invites and scripts.**

```bash
make oidc-dev
```

It starts Keycloak on 127.0.0.1:8080, then shows the database and tenant it is about to change and
asks `[y/N]`. Check that it names your development database, then answer `y`. It:
- writes `.oidc-dev/providers.json`;
- invites alice@dev.test (case manager and admin) and bob@dev.test (legal reviewer and security
  admin), so the tenant has its governing pair and the People page works, and fiona@dev.test
  (finance approver), who decides runs that wait on finance. A database from an earlier run
  keeps its links, and each gets the roles they lack;
- registers the two script clients as services;
- prints three lines for `.env`, ending with the UI client's secret.

It uses whatever database `GAWE_DATABASE_URL` or `GAWE_DB_*` names and doesn't check that it is
local, so never point it at a shared one. It never edits `.env` and never migrates. Running it
again is safe. `make oidc-dev ARGS="--tenant NAME"` picks another tenant.

Keycloak reads the realm file only when its container is created. After the realm file changes
(as when it gained the `/login/refused` return address), recreate it, then run `make oidc-dev`
again and restart `make api`:

```bash
docker compose --profile oidc up -d --force-recreate keycloak
```

The realm gives alice, bob and the scripts fixed IDs, so recreating the Keycloak container keeps
their links working. A database linked under a realm from before the IDs were fixed refuses
them with "That account can't sign in to GAWE". There is no unlink command yet, so start from a
fresh development database: `docker compose --profile oidc down -v` deletes all of its data, then
redo step 1.

**3. Switch the API to OIDC.** Paste the three printed lines (`GAWE_AUTH=oidc`,
`GAWE_OIDC_PROVIDERS=…`, `GAWE_OIDC_KEYCLOAK_SECRET=…`) at the end of `.env`.

**4. Start the API and the UI**, each in its own terminal, and stop any copy already running first:

```bash
make api
```

```bash
make ui-dev
```

The API needs a model to start: with a Claude model in `GAWE_LLM_MODEL`, install its SDK once
(`pip install -e ".[llm]"`) and set `ANTHROPIC_API_KEY`. Signing in calls no model; starting a
run calls Claude and is billed.

**5. Sign in.** Open http://localhost:3000 and choose "Sign in with Keycloak (local test realm)".
Sign in as `alice`, `bob` or `fiona`. Their passwords are test fixtures in the realm file; this prints
them:

```bash
python3 -c 'import json; r=json.load(open("keycloak/gawe-realm.json")); [print(u["username"], c["value"]) for u in r["users"] if not u.get("serviceAccountClientId") for c in u.get("credentials", [])]'
```

**Carol is in the realm but not invited**, so signing in as `carol` shows "That account can't
sign in to GAWE", and GAWE signs her out of Keycloak at once ([Refused sign-ins](#refused-sign-ins)).
To try an invite, sign in as Alice, invite carol@dev.test on the People page,
then switch to Bob and approve it. Carol can sign in after that.

**To switch from Alice to Bob**, sign out of GAWE, then use the **Sign out of Keycloak** link on
the page that follows, then sign in as `bob`. Without the second step, Keycloak signs you
straight back in as Alice; [Signing out](#signing-out) says why.

**Back to token mode:** remove the three lines from `.env` and restart `make api` and
`make ui-dev`. `docker compose --profile oidc stop keycloak` stops Keycloak. `make down` stops and
removes both Postgres and Keycloak, keeping their data.

**If `make api` can't reach the database:** Postgres listens on 127.0.0.1 only. If your `.env`
sets `GAWE_DB_HOST=localhost`, the error starts with a failed IPv6 attempt (`::1 … Connection
refused`); read on to the line for `127.0.0.1`, or set `GAWE_DB_HOST=127.0.0.1`. Two checkouts
can't both use port 5432: give one `GAWE_DB_PORT=5433` in its `.env` and run `make down up` there.

`make test-oidc-live` runs the live tests against the container (Keycloak must be running).

## Any other provider

1. **At the provider**, create a confidential web application:
   - authorization code flow, with PKCE (S256) if the provider asks;
   - callback `https://<ui host>/auth/callback/<name>`, where `<name>` is the provider's name in
     GAWE's file;
   - scopes `openid email profile`;
   - email shown in the ID token, and marked verified only when it is;
   - the person's name in the ID token as `name` (see [Names](#names)).
2. **Put the client secret** in an environment variable for the API, for example
   `GAWE_OIDC_ACME_SECRET`. Never in the provider file.
3. **Write the provider file** and point `GAWE_OIDC_PROVIDERS` at it:

   ```json
   {"providers": [{
     "name": "acme",
     "display_name": "Acme sign-in",
     "issuer": "https://login.acme.example/",
     "client_id": "…",
     "client_secret_env": "GAWE_OIDC_ACME_SECRET",
     "redirect_uri": "https://gawe.acme.example/auth/callback/acme",
     "tenant_id": "<GAWE tenant id>",
     "machine_profile": null
   }]}
   ```

   Optional keys: `trusted_audiences` (extra ID-token audiences, normally none),
   `machine_profile` and `api_audience` (for scripts, below), `token_auth`
   (`client_secret_basic`, the default, or `client_secret_post`), and `refused_return_uri`
   ([Refused sign-ins](#refused-sign-ins)).

   The issuer decides the tenant: one provider per tenant. At startup the API refuses unknown
   keys, two providers sharing a name, issuer, callback or tenant, a callback whose last segment
   isn't the name, an unset secret variable, and a discovery document whose issuer differs from
   the configured one by even one character, that isn't https (plain http only to this machine),
   or that lists PKCE methods without S256.
4. **Set** `GAWE_AUTH=oidc` and `GAWE_STORE=postgres`, and optionally `GAWE_SESSION_SECONDS`
   (default 3600) and `GAWE_SESSION_IDLE_SECONDS` (default 1800). Set the UI's
   `GAWE_UI_SECURE_COOKIE=1` behind HTTPS.
5. **Invite the first admin and security approver** with the operator commands below; after
   that, admins invite people from the People page.

## Running it for real

`make api`, `make ui-dev` and `make demo` are for one machine: they bind to 127.0.0.1, read
`.env`, and `make ui-dev` runs Next.js's development server. For people on other machines, run
the built UI and put both servers behind HTTPS. This is what GAWE assumes; it ships no installer,
container image or proxy setup.

**What must exist first**
- Postgres at the latest migration (`make migrate`, or `alembic upgrade head` with the owner's
  login), with the limited `gawe_app` role the API connects as (`make app-role`).
- The app registered at the sign-in provider and the provider file written
  ([Any other provider](#any-other-provider), steps 1–4). Its `redirect_uri` is on the UI's
  public address.
- Nothing about people. Groups and roles at the provider are ignored; GAWE keeps its own.

**1. The API.** Start it with the same command `make api` runs, the environment set by your
service manager instead of `.env`:

```bash
uvicorn --factory gawe.api.main:create_app_from_env --host 127.0.0.1 --port 8000
```

Keep it on 127.0.0.1, or on a private network only the UI reaches. Browsers never call the API:
the UI's server does.

**2. The UI.** Build it once per release, then serve the build:

```bash
cd ui && npm ci && npm run build
```

```bash
cd ui && GAWE_API_URL=http://127.0.0.1:8000 GAWE_UI_SECURE_COOKIE=1 npm run start -- -H 127.0.0.1
```

`npm run start` serves on port 3000; without `-H` Next.js listens on every address. Put an HTTPS
proxy in front of it on the public address. Set `GAWE_UI_SECURE_COOKIE=1` whenever it is behind
HTTPS, or the session cookie can travel over plain HTTP. Never set `GAWE_UI_DEMO` here.

**3. The first two people.** At this point the sign-in page works, but it refuses everyone with
"That account can't sign in to GAWE": nobody is invited. Invite one admin and a different
security admin with the [operator commands](#operator-commands), and have both sign in once.

**4. Everyone else.** The admin invites people on the People page, and the security admin
approves each invite that adds access. Each invited person signs in through the provider; the
first sign-in links them by verified email.

**"That account can't sign in to GAWE"** means GAWE refused someone the provider accepted; see
[Refused sign-ins](#refused-sign-ins).

## Operator commands

They use the database owner's login and ask before writing (`--yes` skips the question).

`invite`, `roles`, `disable` and `enable` refuse to leave the tenant without a governing pair:
an active `admin` and a different active `security_admin`. A new tenant has no pair yet, so its
first setup needs `--allow-no-governing-pair`; so does recovery. Each of these commands is
recorded as a people change, applied by the operator.

```bash
python -m gawe.admin invite --tenant acme --email ann@acme.example --role admin --allow-no-governing-pair
python -m gawe.admin invite --tenant acme --email bo@acme.example --role security_admin --allow-no-governing-pair
```

The pair counts active people only, so every command needs the flag until Ann and Bo have
signed in. After that, inviting others needs none.

| Command | What it does |
|---|---|
| `invite` | adds an invited person with roles; the first sign-in links them |
| `link --issuer URL --subject ID` | links a person by subject instead of email (for providers whose emails can't be trusted) |
| `disable` / `enable` | `disable` refuses their next request, ends their sessions and open streams within 6 seconds; `enable` restores them |
| `roles --add R --remove R` | changes a person's roles |
| `add-service --issuer URL --subject ID --client ID --name N --role R` | registers a script |
| `sessions` | lists a person's open sessions |
| `prune --days 30` | deletes old sign-in requests and ended sessions |
| `check` | lists rows that break the identity rules |

Once a tenant has its pair, people are changed through the API and the People page instead
(M33, [Changing people](api.md#changing-people-m33)): an admin proposes, and anything that adds
access waits for a different security approver. The commands stay for first setup and recovery.
They take the same tenant lock and keep the same pair, and each is recorded as a people change
with `source` `operator`, which the People page lists.

## Scripts

A script gets an access token from the provider with the client-credentials grant and sends it
as `Authorization: Bearer <token>`. GAWE accepts it when:

- the provider has a machine-token profile (below) and `api_audience` is set;
- the token passes that profile: signature, algorithm and key, exact issuer, the API audience,
  `exp` in the future, `iat` not in the future;
- its subject is registered with `add-service`, with the same client ID, and the service is
  active.

The registration is what tells a script from a person: a person's access token for the same API
is refused. A token works until its `exp`. A service may only start, list, read, cancel and
stream its **own** runs, and call `/v1/me` and `/v1/tools`; everything else is `403`, and
another caller's run is `404`.

To find a script's subject, decode one of its tokens (its `sub`). For Keycloak it is the service
account's user ID, not the client ID.

### Machine-token profiles

| Profile | For | Checked in addition to the shared rules | Status |
|---|---|---|---|
| `keycloak` | Keycloak service accounts | header `typ` `JWT`; payload `typ` `Bearer`; `azp` is the client; `aud` contains the API audience (add an audience mapper to the script's client) | confirmed against Keycloak 26.8.2 |
| `rfc9068` | providers issuing RFC 9068 access tokens | header `typ` `at+jwt`; `client_id` and `jti` present | built to the RFC; no provider tested |
| `entra` | Entra ID v2 app-only tokens | `ver` `2.0`; `idtyp` `app` and no `scp`, so user tokens are refused; `azp` is the client | built to Microsoft's docs; not tested against a tenant |
| `okta` | Okta **custom** authorization servers | issuer path `/oauth2/{id}` (the org server is refused); `cid` is the client | provisional: not yet checked against a real Okta token |
| none | Google, and any provider without a profile | scripts can't use the provider | |

Opaque access tokens and token introspection aren't supported.

## Signing out

Signing in opens two sessions in the browser: one at the provider (Keycloak here; at a company,
the Okta or Entra sign-in that also covers email and other apps) and GAWE's own. **Sign out** in
GAWE ends GAWE's session only. It doesn't end the provider's, because that would sign the person
out of every other app that uses it (design D8).

So after signing out of GAWE, the provider still remembers the person in that browser, and the
next "Sign in with …" may go straight through without asking for a password. The page shown after
signing out says this and names the provider. If the provider publishes a sign-out page (the
`end_session_endpoint` in its discovery document; Keycloak, Okta and Entra all do), the page links
to it as **Sign out of …**. That page belongs to the provider, which may ask to confirm.

Use the link:
- on a shared computer, so the next person can't sign in as you;
- to sign in as someone else in the same browser, as when switching between test people.

## Refused sign-ins

GAWE refuses someone the provider accepted when they aren't invited, are disabled, their provider
doesn't mark the email verified, or the invite is already linked to a different provider
account. The API log says which, as `sign-in refused: not_invited`, `not_active`,
`email_unverified` or `already_linked`. GAWE opens no session, but the provider has already
signed the person in, so the next "Sign in with …" in that browser would go straight back as
them. What happens next depends on the provider file:

- **With `refused_return_uri`**, GAWE signs them out of the provider at once. The browser goes
  to the provider's sign-out page with the ID token it just checked (`id_token_hint`), so the
  provider ends that session without asking, and comes back to that address, which shows
  "That account can't sign in to GAWE" and that they were signed out. The next sign-in asks
  for a password. Set it to the UI's `/login/refused`, for example
  `https://gawe.acme.example/login/refused`, and register the same address at the provider as
  a post-logout redirect (Keycloak: *Valid post logout redirect URIs*). The provider must
  publish a sign-out endpoint; without one the setting does nothing.
- **Without it** (the default), the refused page links to the provider's sign-out, as after
  [signing out](#signing-out), and the person uses it themselves.

Leave it off for a company provider whose session covers other apps: signing out there signs
the person out of their email and the rest too (design D8). `make oidc-dev` turns it on for the
local Keycloak, which holds nothing else. The ID token travels in the sign-out address, so it
reaches the browser's history and the provider's log (T76).

## Disabling someone

Disable people **in GAWE**: on the People page, or with `python -m gawe.admin disable`. That is the guarantee: their next
request is refused and open streams end within 6 seconds.

Disabling them only at the provider depends on the provider. Their GAWE session still works until
it ends (at most an hour); after that GAWE sends them back through the provider, which may sign
them in silently if its own session is still alive. The live test checked Keycloak 26.8.2
(2026-12-03): with the person disabled in Keycloak while their Keycloak session was still open,
Keycloak showed its login form and issued no code, so they could not sign in again. Other
providers may differ; disable people in GAWE as well when it matters.

## Names

GAWE shows people by name (M36). It reads the `name` claim **from the ID token only**, at each
sign-in, and doesn't call the provider's UserInfo endpoint.

- **A valid name replaces the stored one**, from the first sign-in on, so the provider's name wins
  over the operator's `--name`. A rename at the provider shows after that person's next sign-in.
- **A missing claim keeps the stored name** silently: the operator's `--name`, or none, in which
  case people show by email.
- **A claim GAWE refuses** (not text, control or format characters, empty, over 100 characters;
  [the rule](api.md#people-and-names-m36)) also keeps the stored name. The API log says which
  provider and why, never the value. Sign-in goes ahead either way.

Asking for the `profile` scope doesn't make every provider put `name` in the ID token. Set the
application up so it does:

| Provider | What to set | Status |
|---|---|---|
| Keycloak | Nothing: the `profile` client scope's "full name" mapper puts `name` (first and last name) in the ID token by default. Lock name editing in the realm's user profile: `firstName` and `lastName` editable by `admin` only. The test realm does both | confirmed against Keycloak 26.8.2 (2026-12-05): a rename by an admin shows at the next sign-in; a person's own rename through the account API is refused with `error-user-attribute-read-only` |
| Entra ID | v2.0 ID tokens carry `name` (the user's display name) when `profile` is asked for. Check that people can't edit their own display name, which Entra allows only where an admin has turned it on | provisional: from Microsoft's docs, not tested against a tenant |
| Okta | Check that `name` is in the ID token the token endpoint returns. If it isn't, add a claim `name` to the authorization server, included in the ID token always. Check that the profile editor doesn't let people change their own first and last name | provisional: not yet checked against a real Okta tenant |

**Who controls the name matters.** Companies usually feed names from HR and stop people from
editing them, and should. GAWE never decides anything by name, and every decision and request line
shows the email or user id beside it, so a misleading name can be seen through
([threat model](threat-model.md), T64), but it can still mislead someone who reads quickly.

## Limits

- One provider per tenant. People are disabled, never deleted; scripts and links by subject stay
  operator commands.
- Sign-out ends the GAWE session, not the provider's; the page links to the provider's sign-out
  when it publishes one.
- Revoked streams may send events for up to 6 seconds, expired ones for about a second; the idle
  limit can end a session up to a minute early.
- Email matching uses Postgres `lower()`; GAWE trusts the provider's `email_verified`.
- Names come from the ID token only (no UserInfo), and change at the person's next sign-in.
- Not included: SAML, SCIM, refresh tokens, group-based roles, step-up MFA.
