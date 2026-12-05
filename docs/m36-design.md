# M36 — Show people by name

Status: **Revision 2, approved by the owner 2026-12-04** with the four recommended answers in
[Before implementation](#before-implementation); **built 2026-12-05** (S1–S4). Plan:
[m36-plan.md](m36-plan.md). Base: `main` with M35 merged. M33 (governed roles) stays reserved and
separate. Revision 1 was reviewed on 2026-12-04; see
[Changes from revision 1](#changes-from-revision-1).

## The problem

GAWE shows people as user ids everywhere. When bob rejects a step, alice's run page says
"Rejected by 00000000-0000-0000-0000-0000000c10b1". Before M32 that was a dev and demo
inconvenience. With OIDC, people sign in as themselves through their company's provider, and
the id is GAWE's internal uuid: not their provider account, not their email, and not anything
they saw at sign-in. M34 made this more visible, because the run page now says who decided each
step and the "who" can't be read.

The company's provider knows everyone's name. Set up to put it in the ID token, it sends it at
sign-in. This milestone shows people by that name.

## What the code does today

- **The name column is there, and nothing reads it.** `users.display_name` (0001) is nullable
  text. It is written by:
  - `python -m gawe.admin invite --name` and `add-service`, where a name is required;
  - `scripts/seed_dev.sql`;
  - the demo's Postgres seed (`"Alice (Careful Co., Case manager)"`).

  No API view reads it.
- **The sign-in asks for the profile scope and drops the name.** It requests
  `openid email profile` (`src/gawe/auth/flow.py`, `SCOPE`). `check_id_token` keeps only issuer,
  subject, email and `email_verified` (`src/gawe/auth/oidc/id_tokens.py`).
- **The profile scope doesn't guarantee a name in the ID token.** OpenID Connect lets a provider
  return profile claims from the UserInfo endpoint instead, and a requested claim may be absent.
  - Keycloak's default `profile` mappers put `name` in the ID token.
  - For Entra and Okta it depends on the app's token configuration, which the plan checks.
    GAWE's `okta` profile is already provisional.
- **The app can't write names.** `gawe_app` may update only `users.status` (0014). Linking and
  sign-in run as `gawe_app` (`src/gawe/auth/linking.py`). Only operator commands, which run as
  the owner role, insert names.
- **Row locks.**
  - An ordinary sign-in locks the person `FOR SHARE` in `_ordinary` and requires them to be
    active.
  - A first sign-in locks the invite `FOR UPDATE`.
  - `disable` locks the person `FOR UPDATE` (`_person(lock=True)` in `src/gawe/admin/commands.py`).

  So a disable and a sign-in run one after the other. Two sign-ins of the same person can hold
  `FOR SHARE` at the same time.
- **Email is the invite key and is set only by an operator.** A person always has one; a service
  never does (0014's check). The first sign-in links by verified email; later ones match on
  (issuer, subject), and a changed email at the provider changes nothing in GAWE.
- **Token mode has no names.** The token file maps a hash to tenant, user and roles
  (`src/gawe/api/auth.py`). The memory store has no `users` table. The demo's people do have
  names (`src/gawe/demo/companies.py`, `Person.name`), but only the Postgres seed uses them.
- **Where the UI shows an id:**

  | Page | What it shows |
  |---|---|
  | The header (`Shell`) | `me.user_id` |
  | The runs list | `acting_user_id` |
  | The run page | "started by"; each step's decision (M34) |
  | The audit page | `event.actor` (a user id, `gawe.system`, or another system actor) |
  | Approval and hand-off cards | `requested_by` |
  | The settings page | `proposed_by` and `decided_by` |

- **The list endpoints return bare JSON arrays** (`GET /v1/runs`, `/v1/approvals`,
  `/v1/handoffs`, `/v1/runs/{id}/audit`). Adding a list of the people a response mentions would
  change their shape.
- **Who can read what:**
  - every person in the tenant can read every run;
  - a script (a service) can read only its own runs and call the routes in `SERVICE_ROUTES`,
    which is default-deny.

## Goals

1. Every place the UI shows a person shows their name, and also shows something the person can't
   choose, so two people can be told apart and a misleading name can be seen through.
2. Where the provider puts the name in the ID token, it stays current without an operator.
3. Nothing that decides anything uses a name: permissions, policy, the models and the audit trail
   all keep the user id.
4. Token mode and the demo show names too.

## Not in this milestone

- **The UserInfo endpoint.** GAWE reads the name only from the ID token. A provider that sends it
  only from UserInfo shows the operator's name, or the email.
- **SCIM provisioning** (names and deactivation pushed by the provider). Larger, and closer to
  M33. Until then, a renamed person's new name shows from their next sign-in.
- **Directory lookups** (Microsoft Graph, Okta Users API) from GAWE. These need standing read
  access to the company directory.
- **Updating the email from the provider.** The email stays the operator's invite address.
- **Names as they were at decision time.** Pages show the current name (D6).
- **Names inside other API responses**, searching for people, avatars, and names in
  notifications.
- **Names in the admin CLI's output.** It already works by email.

## Decisions

**D1. Where the name comes from, and which one wins.**
- `users.display_name` is the one name a user has.
- An operator sets it with `invite --name` or `add-service --name`, as today.
- When a person signs in and the ID token carries a valid `name` that differs from the stored
  one, the provider's name replaces it. So the operator's name covers the time before the first
  sign-in, and a provider that doesn't send `name`.
- Services keep the operator's name, since they have no ID token.
- GAWE doesn't fall back to `preferred_username` (in Entra that is usually the UPN, not a name),
  `given_name`/`family_name`, or the email. With no name, the UI shows the email (D5).

What GAWE does with the claim:

| The `name` claim is | Sign-in | Stored name | Log |
|---|---|---|---|
| Absent | succeeds | kept | nothing |
| Present and valid (D2) | succeeds | replaced if it differs | nothing |
| Present but not a string, or invalid (D2) | succeeds | kept | the reason code, never the value |

A bad name is never a reason to refuse someone.

**D2. One rule for names, applied in a fixed order, wherever a name comes in or goes out.**

A single function, `display_name(raw) -> str | None`:
1. refuses a non-string;
2. **refuses the raw value if it contains any control or format character** (Unicode categories
   Cc and Cf). That category includes tab, newline, bidi overrides and zero-width characters.
   This check comes first, so whitespace handling can't hide a tab or newline;
3. normalises to NFC;
4. trims, and collapses runs of space separators (category Zs) to one ASCII space;
5. refuses an empty result, or one longer than 100 characters.

Where it applies:
- **the ID token claim** (D1): a refused claim keeps the stored name;
- **the operator commands**: `invite --name` and `add-service --name` refuse a name the rule
  refuses;
- **the token file** (D7): a refused name stops startup, as other token-file errors do;
- **reading a name for the API** (D5): a stored name the rule refuses comes back as `null`, and
  the UI falls back.

The read check is the guarantee that a bad name never reaches the UI. It covers old rows and
rows written outside GAWE. Migration 0015's check (D4) is a cleanup of existing rows, and it
can't test for Cf characters.

**D3. The sign-in's lock and write.**
- `_ordinary` locks the person **`FOR NO KEY UPDATE`** instead of `FOR SHARE`, still requiring
  them to be active.
  - Two sign-ins of the same person then run one after the other. With `FOR SHARE`, both would
    hold the lock, both would try to update the name, and Postgres would end one as a deadlock.
  - `disable`'s `FOR UPDATE` conflicts with `FOR NO KEY UPDATE`, so a disable and a sign-in
    still run one after the other, in either order, as today.
  - The new session row's foreign key check takes `FOR KEY SHARE`, which doesn't conflict.
  - The cost: one person's simultaneous sign-ins wait for each other. Each holds the lock for a
    few milliseconds.
- The name is written under that lock, after the active check and before the session opens:
  `UPDATE users SET display_name = :name WHERE id = :user AND display_name IS DISTINCT FROM :name`.
- A first sign-in already holds `FOR UPDATE` on the invite, and writes the name with the link.
- A disabled person's sign-in is refused before the write, so it never changes their name.

**D4. Migration 0015: a grant and a check.**
- `GRANT UPDATE (display_name) ON users TO gawe_app`.
- A check: `display_name` is null, or 1–100 characters long, equal to its own trim, and free of
  control characters (`!~ '[[:cntrl:]]'`).
- Like 0014, it first lists any rows that would break the check and refuses if there are any.
- The schema test gains the grant.
- Downgrade drops the check and revokes the grant.
- No column changes and no data changes.

**D5. A lookup route, and what the UI shows.**

`GET /v1/people?id=…&id=…` takes at most 100 ids and returns `[{user_id, kind, name, email}]`
for the ids that belong to users in the caller's tenant:
- **The boundary is tenant membership.** The route takes any id, so it isn't proof that the
  caller has seen that id. It answers for people in the caller's own tenant, who can already
  read every run there. An unknown id and an id from another tenant are both simply left out.
- `name` is null when unset or refused by D2. `email` is null for services, and for a token-mode
  person whose entry has none.
- Disabled people are still returned, because old runs still mention them.
- **People only.** The route is not in `SERVICE_ROUTES`, so a script gets `403`.
- `GET /v1/me` gains `name` and `email` (additive) for the header.

The UI collects the ids a page mentions and removes duplicates. It looks them up in batches of
100, sent at the same time. A failed batch leaves its ids unlabelled and never breaks the page.
A pure helper labels each id:

| The id is | On a decision or request line | In a table or the header |
|---|---|---|
| A person with a name and email | **Name** · email | Name |
| A person with a name, no email | **Name** · user id | Name |
| A person with an email, no name | email | email |
| A person with neither | user id | user id |
| A service with a name | **Name** (script) | Name (script) |
| A service with no name | user id (script) | user id (script) |
| `gawe.system` | GAWE, as M34 does now | GAWE |
| Not returned (unknown, or its batch failed) | user id | user id |

- **Decision and request lines** are a step's decision, an approval or hand-off card's
  "Requested by", and the settings page's "proposed by" and "decided by". They always show
  something the person can't choose (the email or the user id) beside the name.
- **The audit page** is where attribution gets checked, so each actor cell shows the label and,
  as visible secondary text, the user id. It isn't on hover only.
- **The runs list and the header** show the label, with the email and the user id in the title.
  Hover is enough there, because the run page shows the full line.

Alternatives considered:
- **Names inside every view**, as `decided_by_name` and similar. That means about ten new
  fields, plus a change to every list's assembly. Putting a `people` map on list responses would
  break their bare-array shape.
- **A tenant-wide directory listing.** It returns the same tenant's people, but all of them at
  once, including invited people who have never acted. Lookup by id answers only what a page
  asks for.

**D6. What a name on a page means.**
- **It is the person's current name**, not their name when they acted. A renamed approver shows
  under the new name on old decisions.
- **The email is the address the person was invited with.** It isn't a verified, current address
  at their provider, and it can be stale.
- **The user id is the record.** The audit trail, the step trace and every stored decision keep
  it.

`docs/api.md` says this. So does a line on the audit page: "Names and emails are current; the
user id is what the audit trail records."

**D7. Token mode and the demo.**

A `People` lookup has two backends:
- **The Postgres store reads `users`**, in either auth mode. Dev and demo Postgres already have
  seeded names.
- **The memory store reads the token file.**
  - Each entry may carry an optional `name` and `email`.
  - Entries are keyed by (tenant, user). A person with several tokens has several entries. If two
    of them give different names or emails, startup stops. A missing field in one entry doesn't
    conflict with a value in another.
  - Names pass D2 at load, and emails must contain `@`.
  - `write_tokens` (the demo) and `scripts/gen_dev_tokens.py` write both fields.
  - An entry without them stays valid, and its id falls back as in D5.
  - Neither field is a secret. Both sit next to the hashes, which already aren't secret.

**D8. Names are display only, and can mislead.**

Names never decide anything:
- Permissions, roles, policy, the models, the audit trail, events and benchmarks all keep user
  ids.
- No name is written to an audit payload, sent on the event stream, or passed to a model or to
  policy.

What a misleading name can do, and the answers:
- **A person sets their provider name to someone else's.** For example, alice renames herself
  "Bob Legal-Reviewer". Some providers let people edit their own name (D9). The answer is that
  every decision and request line shows the email or user id beside the name (D5). The person
  can't change either in GAWE, and both are unique in the tenant.
- **A person names themself "GAWE".** System closures never render as "by <name>". M34 shows
  them as "Closed by GAWE: …". A person called GAWE shows as "Rejected by GAWE ·
  alice@corp.example".
- **Bidi overrides, invisible characters and line breaks** are refused on the way in and on the
  way out (D2).
- **Markup** is shown as text. React escapes it, as it does for M34's reasons, and a render test
  covers it.

This becomes threat row T64.

**D9. Provider setup, written down.**

`docs/oidc.md` says:
- GAWE reads `name` from the ID token only, and doesn't call UserInfo;
- each provider's app must be set up to put `name` in the ID token. The doc gives the Keycloak
  mapper setting. For Entra and Okta it says what to check, marked as checked or provisional,
  like the script profiles;
- without it, people show under the operator's `--name`, or their email;
- companies usually feed names from HR and stop people editing them, and should.

The local Keycloak realm is set so people can't edit their own first and last names. The plan
checks how Keycloak 26.8 does that; if it can't be done in the realm file, the doc says so
instead.

**D10. Live updates.**

`LiveRefresh` re-renders the server page, and that re-fetch includes the lookups. So a decision
that arrives live shows the decider's name with nothing extra. A name changed at the provider
shows after that person's next sign-in and the viewer's next page load.

**D11. Docs.**
- `docs/api.md`: `/v1/people`, the `me` fields, that names are display only, and D6.
- `docs/oidc.md`: D9.
- `docs/demo-script.md`: names now show.
- `docs/roadmap.md`: the M36 row. The known limit "People show as user ids…" is replaced by the
  limits in "Not in this milestone" that remain (rename on next sign-in, no UserInfo), and SCIM
  stays a candidate.
- The threat model: T64.

## Tests

- **The name rule (unit), one test per row of D2's order:**
  - a good name;
  - a non-string;
  - a tab and a newline, refused before whitespace is collapsed;
  - a bidi override and a zero-width space;
  - NFC, where a decomposed accent comes out composed;
  - a no-break space and a run of spaces, collapsed;
  - empty after trimming;
  - 100 characters accepted and 101 refused, counted after normalising.
- **The claim (unit):** absent, valid, and invalid, giving D1's table: the outcome, the stored
  name, and a log line only for invalid, with the code and without the value.
- **Sign-in (Postgres, throwaway schema):**
  - a first sign-in stores the name;
  - a later sign-in with a new name replaces it;
  - the same name causes no write (checked by `xmin`);
  - an absent or invalid claim keeps the name;
  - a disabled person's refused sign-in leaves the name alone;
  - a service's name is never touched by a person's sign-in.
- **Races (Postgres, two connections, as M32's linking tests do):**
  - two sign-ins of the same person with a new name, at the same time: both succeed, with no
    deadlock, and the name is one of the two;
  - disable and sign-in, each committing first: if disable wins, the sign-in is refused and the
    name unchanged; if the sign-in wins, disable revokes the new session.
- **Migration 0015:**
  - round trip up and down on a throwaway database;
  - refusal with a list for each kind of bad existing row;
  - the schema test's grants;
  - `gawe_app` can update `display_name` and still can't update `email`.
- **`/v1/people`:**
  - the caller's tenant only, with an other-tenant id left out exactly like an unknown one;
  - at most 100 ids;
  - a service gets `403`;
  - a disabled person is still returned;
  - a service comes back with `email: null`;
  - a stored name with a format character, written as the owner role, comes back as `null`.
- **The token file:**
  - names and emails read by (tenant, user);
  - an entry without them is valid;
  - two entries for one person with different names stop startup, and so does a name the rule
    refuses;
  - one entry with a name and one without is fine.
- **Boundary (extends M34's D4 test):** a person's name, set to a unique marker, appears in no
  policy input, model request, history read or audit payload.
- **UI:**
  - node tests for the label helper, one per row of D5's table, for both columns;
  - node tests for batching: duplicates removed, 250 ids sent as three batches, and a failed
    batch leaving its ids unlabelled while the others are labelled;
  - render tests:
    - a decision line with name and email;
    - name and user id when there's no email;
    - a person with no name;
    - a service;
    - an unlabelled id;
    - the audit cell's visible user id;
    - a name with markup shown as text;
  - the header's name.
- **Live (`GAWE_OIDC_LIVE`, Keycloak):** sign in, rename the user through the admin API, sign in
  again, and the new name is returned.
- **Benchmarks:** all groups identical to their current baselines. No engine change is
  expected.

## Before implementation

The owner decides:
1. **Should the provider's name replace the operator's from the first sign-in (D1)?**
   Recommended: yes. The other choice is to keep the operator's name once set, which goes stale
   when people change names.
2. **Should decision and request lines always show the email or user id beside the name (D5,
   D8)?** Recommended: yes, because it is the answer to a self-chosen misleading name.
3. **Should `/v1/people` be closed to scripts (D5)?** Recommended: yes. A script can still read
   ids on its own runs, and nothing it does needs names.
4. **Is migration 0015 (a grant and a check, no new columns) acceptable?** Without the grant,
   the sign-in can't refresh names, and only operators set them.

As with M34, every existing database holds development, demo or test data (owner, 2026-12-04).
0015 only adds a grant and a check that existing rows are listed against first. The private dev
database stays at 0012 unless the owner asks.

## Changes from revision 1

From the owner's review on 2026-12-04:
1. **The sign-in's lock (D3).** `_ordinary` takes `FOR NO KEY UPDATE`, not `FOR SHARE`, so two
   sign-ins of the same person can't deadlock on the name write. The order with disable is kept.
   Race tests were added for concurrent sign-ins and for disable against sign-in.
2. **`name` isn't guaranteed in the ID token.** The problem statement no longer says the
   provider always sends it. GAWE supports providers set up to put `name` in the ID token,
   `docs/oidc.md` says how (D9), and UserInfo is listed as not in this milestone. An absent claim
   keeps the stored name.
3. **Batching and partial data (D5).** The UI removes duplicate ids and looks them up in batches
   of 100. The label table now covers a service with no name, a person with neither name nor
   email, and a person with a name but no email, who shows with the user id on decision and
   request lines.
4. **One name rule, in a fixed order (D2).** Control and format characters are refused on the
   raw value before whitespace is touched. The same rule covers the claim, the operator
   commands, the token file and every name the API returns. Stored names that fail it come back
   as `null`.
5. **What a name on a page means (D6).** It is the current name; the email is the invite
   address and can be stale; the user id is the record. The API docs and the audit page say so.

Smaller changes:
- The route's boundary is described as tenant membership, not "ids the caller already has"
  (D5).
- The token file is keyed by (tenant, user), and conflicting entries stop startup (D7).
- The audit page shows the user id as visible text, not only on hover (D5).
- An absent claim is silent; only an invalid one is logged (D1).
