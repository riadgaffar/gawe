# M36 build plan

Status: **Approved by the owner on 2026-12-04; done 2026-12-05, merged to `main`.** It implements D1–D11 in
[m36-design.md](m36-design.md), revision 2, approved by the owner on 2026-12-04 with the four
recommended answers. No paid model calls; runs are driven by the scripted model or test doubles.

## Working rules and verification

Work on a new branch, `display-names`, from `main` (M35 merged, plus the committed M36 design and
this plan). Do not commit, stage or push. The owner reviews and commits each checkpoint.

**Databases.** Migration 0015 and every Postgres test run only in throwaway `gawe_store_*`
schemas or a throwaway database:
- scripts that call `psql` or Alembic run under bash with `set -euo pipefail` and print their
  target first;
- the private dev database's Alembic version is recorded before and after each step, and must
  stay at 0012;
- the demo's `gawe_demo` database and public's databases are not migrated unless the owner asks.

Run S1–S4 in order and stop for owner review after each, with:
- the diff summary;
- the verification output, with a log in an ignored `bench-results/m36-sN-*.txt`;
- known limitations;
- a suggested one-line commit message.

If verification fails twice on the same step, stop and report. A change to approved semantics
needs a new owner decision; routine details may be settled here and recorded.

At each checkpoint run:
- `make check` (in the background, with `.venv/bin` on `PATH`; it takes about ten minutes) and
  `make check-docs`;
- every benchmark group with records identical to its latest baseline, compared field by field.
  These are M34's six groups (`20261203T220858Z-scripted` 38, `…220900Z-integrity` 23,
  `…220900Z-undo-integrity` 4, `…220902Z-replay` 9, `…220903Z-record-changes` 18,
  `…220904Z-demo` 26) and M35's `20261205T024050Z-effects` (32 cases, 38 findings). A step that
  moves one reports it first;
- `make test-schema` and `make test-integration` when Postgres code or SQL changes (S1, S2);
- `make ui-check` when the UI changes (S3), with Node 22 first on `PATH`;
- `make test-oidc-live` against the local Keycloak when sign-in changes (S1, S4).

## S1. The name rule, migration 0015 and the sign-in (D1, D2, D3, D4)

- **The rule:** `display_name(raw) -> str | None` in a new `src/gawe/auth/names.py`. It applies
  D2's order: refuse non-strings; refuse Cc or Cf in the raw value; NFC; trim and collapse Zs;
  1–100 characters. It also returns a reason code for logging.
- **The claim:** `IdTokenClaims` gains `name: str | None` and `name_problem: str | None`. These
  are set by `check_id_token` through the rule. An absent claim gives both as `None`.
- **The sign-in** (`src/gawe/auth/linking.py`):
  - `_ordinary` locks `FOR NO KEY UPDATE`;
  - it writes `display_name` with `IS DISTINCT FROM`, under the lock, after the active check and
    before the session opens;
  - `sign_in_person` takes `name`, and the module docstring's lock description is updated;
  - `flow.py` passes the name through, and logs `name_problem` as a code without the value.
- **The operator commands:** `invite --name` and `add-service --name` refuse a name the rule
  refuses, with the reason.
- **Migration 0015** (`migrations/sql/0015_display_names.sql` plus its Alembic wrapper):
  - list rows that break the check, and refuse;
  - add the check;
  - `GRANT UPDATE (display_name) ON users TO gawe_app`;
  - downgrade drops the check and revokes the grant.
- **Tests:**
  - `tests/unit/test_display_names.py`: the rule, one test per row of the design's list,
    including tab and newline refused before collapsing, and 100 accepted and 101 refused after
    normalising.
  - `tests/unit/test_oidc_id_tokens.py`: the claim absent, valid, a non-string, and invalid.
  - Sign-in (`tests/contract/test_identity_postgres.py`):
    - first sign-in stores the name;
    - a later one replaces it;
    - the same name causes no write (by `xmin`);
    - absent and invalid claims keep it;
    - a disabled person's refused sign-in leaves it;
    - a service's name is untouched.
  - The log: an invalid claim logs its code without the value; an absent claim logs nothing.
  - Races, with the existing `race` helper:
    - two sign-ins of one person with a new name both succeed, with no deadlock, and the name is
      one of the two;
    - disable against sign-in, each committing first, keeps today's outcomes and leaves the name
      unchanged when disable wins.
  - A check that the race test fails on the old `FOR SHARE` lock, with a deadlock or a timeout,
    recorded in the step's log.
  - `tests/sql/test_identity.sql`:
    - the check refuses a blank, an over-long and a control-character name;
    - `gawe_app` can update `display_name` and still can't update `email`.
  - The migration: a round trip on a throwaway database, and the refusal listing a bad row.
  - The admin commands refuse a bad `--name`.
  - Live: the existing `make test-oidc-live` still passes.

Suggested commit: `feat(auth): take a person's name from the ID token at sign-in`

## S2. The lookup and its two backends (D5, D6, D7, D8)

- **The port:** a `People` protocol, `lookup(tenant_id, ids) -> list[Person]`. A `Person` is
  `user_id, kind, name, email`.
  - Postgres reads `users` by tenant and ids, cast safely. A malformed id is left out, like an
    unknown one.
  - Every name passes the rule on the way out, and a refused one becomes `None`.
- **The memory backend:** `TokenAuthenticator.from_file` reads the optional `name` and `email`
  and builds a directory keyed by (tenant, user). Loading stops on:
  - a refused name;
  - an email without `@`;
  - two entries for one person that give different values.
- **The API:**
  - `GET /v1/people` takes repeated `id`, at most 100; more gives `422`;
  - the route is left out of `SERVICE_ROUTES`;
  - `MeView` gains `name` and `email`;
  - `PersonView` goes in `src/gawe/api/schemas.py`.
- **Token writers:** `write_tokens` (the demo) and `scripts/gen_dev_tokens.py` write `name` and
  `email`.
  - The demo uses the same name and email as its Postgres seed, `"{name} ({company},
    {title})"` and `{key}@demo.example`, so both backends show the same thing.
  - Dev tokens use the same names and emails as `scripts/seed_dev.sql`, for example
    `Alice (case manager)` and `alice@dev.test`.
- **Tests** (`tests/api/test_people.py`, `tests/unit/test_token_directory.py`, the M34 boundary
  test):
  - `/v1/people`:
    - same tenant only, and an other-tenant id indistinguishable from an unknown one;
    - 100 ids allowed and 101 refused;
    - a service gets `403`;
    - a disabled person is returned;
    - a service has `email: null`;
    - a stored name with a format character, written as the owner role, comes back `null`
      (Postgres);
    - both backends.
  - `/v1/me` with and without a name.
  - The token file:
    - names keyed by (tenant, user);
    - an entry without them;
    - one entry with a name and one without, for one person;
    - conflicting entries, and a refused name, stop loading.
  - Boundary: M34's D4 test gains a marker name for bob. It must appear in no policy input,
    model request, history read, audit payload or run record.

Suggested commit: `feat(api): look up people's names and emails by id`

## S3. The UI (D5, D6, D10)

- **Types:** `PersonView` and the `MeView` fields in `ui/lib/api-types.ts`.
- **Lookup:** `ui/lib/people.ts`:
  - collect ids, remove duplicates, and leave out `gawe.system` and other system actors;
  - split them into batches of 100 and fetch them at the same time;
  - a failed batch gives no entries for its ids;
  - the result is a map.
- **Labels:** a pure helper in `ui/lib/person-label.ts`, `personLabel(id, people, place)`, with
  `place` either `line` or `table`, covering every row of the design's table.
- **Pages** (the decision is the component M34 added; the others are inline today):
  - `StepDecision` and the run page's "started by";
  - `ApprovalCard` and `HandoffCard` "Requested by";
  - the settings page's "proposed by" and "decided by";
  - the runs list;
  - the audit page: the actor cell with the user id as visible secondary text, plus D6's line;
  - the header (`Shell`), from `me`.

  Each page makes its lookups next to its existing fetches.
- **Tests:**
  - node tests for `personLabel`, every row in both places;
  - node tests for batching: duplicates, 250 ids sent as three batches, and a failed batch;
  - render tests: a decision with name and email; name and user id; no name; a service; an
    unlabelled id; the audit cell's visible id and D6's line; markup shown as text;
  - the header's name;
  - existing render tests updated where they now get a label.

Suggested commit: `feat(ui): show people by name, with email or id beside decisions`

## S4. Keycloak, docs and verification (D9, D11)

- **Keycloak:**
  - set the realm's user profile so `firstName` and `lastName` are editable by admins only, if
    Keycloak 26.8's realm export can hold that (its user profile component);
  - if it can't, `docs/oidc.md` and `keycloak/README` say so and how to do it in the console;
  - confirm the realm's `profile` mappers put `name` in the ID token;
  - re-import with `make oidc-dev` against the local Keycloak only.
- **Live test** (`GAWE_OIDC_LIVE`):
  - sign in; rename the user through the admin API; sign in again; the new name is stored;
  - if the realm can lock names, a user's own edit through the account API is refused.

  It uses a throwaway schema, like the existing live tests.
- **Docs:**
  - `docs/api.md`: `/v1/people`, the `me` fields, names as display only, and D6;
  - `docs/oidc.md`: D9, with Keycloak checked and Entra and Okta listed as what to check,
    provisional;
  - `docs/demo-script.md`: names show;
  - `docs/roadmap.md`: the M36 row, the replaced known limit, SCIM still a candidate;
  - the threat model: T64, naming the S1–S3 tests;
  - both completion records.
- **Manual check** in the built-in browser on the in-memory demo:
  - alice's run page shows bob's name and email on a decision as it arrives live;
  - the audit page shows the visible user id;
  - the header shows alice's name.

  An OIDC page check against Keycloak needs a database at 0015. It runs only if the owner names
  a throwaway database or asks to migrate one.
- Every check above.

Suggested commit: `docs: record verified M36 results`

## After S4

Merge to `main`, then the public port when the owner asks: the code, tests and public docs.
`docs/m36-design.md` and this plan go public as other milestones' do; their commit ids become
plain wording.

## Approval and progress record

- Phase 2: design D1–D11 approved by the owner on 2026-12-04 (revision 2), with the four
  recommended answers: the provider's name wins from the first sign-in; decision and request
  lines always show the email or user id; `/v1/people` is closed to scripts; migration 0015 is
  acceptable.
- D10 of M34 still holds: every existing GAWE database holds only development, demo or test
  data (owner, 2026-12-04).
- Phase 3: this plan, approved by the owner on 2026-12-04.
- S1: built 2026-12-04, reviewed and committed by the owner.
  - `gawe.auth.names` (the rule), `IdTokenClaims.name` and `name_problem`, the sign-in's
    `FOR NO KEY UPDATE` lock and name write, the logged reason code, the operator commands' check,
    and migration 0015.
  - Settled here:
    - The rule also refuses line and paragraph separators (Zl, Zp) and lone surrogates (Cs).
      They aren't Cc or Cf, but the design says line breaks are refused, and a lone surrogate
      can't be shown.
    - `name` and `name_problem` default to `None`, so nothing else that builds the claims
      changes.
  - Tests:
    - `tests/unit/test_display_names.py`;
    - four claim tests in `tests/unit/test_oidc_id_tokens.py`;
    - eleven in `tests/contract/test_identity_postgres.py` (names, two races, disable both ways,
      operator names);
    - one in `tests/contract/test_oidc_api_postgres.py` (the stored name and the log);
    - `tests/sql/test_display_names.sql`.
  - The deadlock test, run against the old `FOR SHARE` lock, fails with Postgres's
    `DeadlockDetected`, as the design says (`bench-results/m36-s1-old-lock.txt`).
  - Migration round trip 0014 → 0015 → 0014 → 0015 on a throwaway database: a bad stored name
    stops 0015 with the listed row; the grant and check come and go; seeded names are kept.
  - Found here: **the private dev database was already at 0014, not 0012**, before S1 ran. The
    owner had run `make migrate` while trying the OIDC flow in the private repo, which took it
    from 0012 to 0014. S1 didn't move it (0014 before and after every step).
  - Not run: `make test-oidc-live`. The Keycloak on 8080 is public's container, and the live
    tests change its users; it waits for the owner's say, or S4. (Run in S4, below.)
  - Verification:
    - `make check` 4281 passed, 211 skipped, 11 expected failures (M35's);
    - `make check-docs` 0 problems;
    - `make test-integration` 259 passed, 1 skipped;
    - `make test-schema` 215 checks;
    - all seven benchmark groups identical to their baselines, `effects` included.

    Logs: `bench-results/m36-s1-*.txt`.
- S2: built 2026-12-04, reviewed and committed by the owner.
  - The lookup:
    - `gawe.api.people`: `Person`, the `People` protocol, `NoPeople`, and `PeopleDirectory` for
      the token file;
    - `gawe.db.people_store.PostgresPeople`;
    - every name checked again on the way out.
  - The API:
    - `GET /v1/people` (at most 100 ids, people only);
    - `MeView.name` and `email`;
    - `PersonView`;
    - `main.py` wires Postgres people on Postgres and the token file's on memory.
  - The token file:
    - `TokenAuthenticator.from_file` reads `name` and `email` into `people`, keyed by (tenant,
      user), and stops on a refused name, a bad email or two entries that disagree;
    - the demo's `write_tokens` and `scripts/gen_dev_tokens.py` write the same names and emails
      as their seeds (`shown_name` and `email` in `gawe.demo.companies`).
  - Settled here:
    - `/v1/people` accepts ids in any case on Postgres and returns them in canonical form. A
      malformed id or tenant names nobody.
    - The leak test (M34's D4, now also M36's D8) serves bob's marker name over `/v1/people`
      and `/v1/me` from the same process before and after his decision. The engine has no
      handle on the directory, so for names this test is a guard against a future path.
    - M32's full sign-in test and `tests/api/test_http.py` compared `/v1/me` exactly. Both now
      expect the two new fields. The sign-in test's app is wired with `PostgresPeople`, as `main.py` does on
      Postgres.
    - `/v1/people` is added, on purpose, to the two route lists that force a review of every
      new route: `tests/unit/test_controls.py` (it changes nothing) and
      `tests/api/test_http_services.py` (people only).
  - Known limit: existing token files (`.dev-tokens.json`, an old demo directory) have no names
    until they are made again. `make demo` writes fresh tokens each run.
  - Tests:
    - `tests/api/test_people.py` (9);
    - `tests/unit/test_token_directory.py`;
    - `tests/contract/test_people_postgres.py` (8);
    - two in `tests/unit/test_demo_companies.py` (seed and token file agree; the demo app
      serves names);
    - the name check in the leak test;
    - `/v1/me` with the stored name after an OIDC sign-in.
  - Verification:
    - `make check` 4305 passed, 219 skipped, 11 expected failures (M35's), after the first run caught the three route and `/v1/me` lists above;
    - `make check-docs` 0 problems;
    - `make test-integration` 267 passed, 1 skipped;
    - `make test-schema` 215 checks;
    - all seven benchmark groups identical;
    - the dev database stayed at 0014.

    Logs: `bench-results/m36-s2-*.txt`.
- S3: built 2026-12-04, reviewed and committed by the owner.
  - The lookup and labels:
    - `ui/lib/people.ts`: collect ids once each, never GAWE's own `gawe.*` actors; batches of 100
      sent at the same time; a failed batch leaves its ids unlabelled;
    - `ui/lib/person-label.ts`: every row of the design's table, for a line and for a table;
    - `components/Person.tsx`;
    - `PersonView`, `MeView.name` and `email`, and `client.people`.
  - The pages:
    - the header;
    - the runs list;
    - the run page's "started by" and each step's decision;
    - the audit page (each actor with the user id as visible text, and D6's line);
    - the approval and hand-off cards' "Requested by";
    - the settings page's "proposed by" and "decided by".
  - Settled here:
    - "Started by" on the run page is treated as a line, with the name and the email or id. The
      runs list keeps the short form.
    - The reason is credited to the short label ("Bob Example's reason:"), since the line above
      it already shows the email.
    - The cards are client components, so the approvals page passes each one its requester's
      label.
    - GAWE's other actors (`gawe.executor` and the rest) show as themselves, and are never
      looked up or labelled from a directory.
    - An older API without `/v1/people` makes every lookup fail, which leaves the ids as they
      were.
  - Tests:
    - `ui/tests/person-label.test.ts` (9: each row in both places, a person named "GAWE", a
      `gawe.*` lookalike);
    - `ui/tests/people.test.ts` (5: once each, 250 ids as three batches sent at the same time,
      a failed batch, no call for no ids);
    - one more in `ui/tests/decision-view.test.ts`;
    - `ui/tests/people.render.test.tsx` (9), with the audit and settings pages rendered for real:
      - a decision with name and email;
      - name and user id;
      - email only, a script, and an unknown id;
      - markup shown as text;
      - the visible id;
      - the audit page's actors and line;
      - the settings page, with a failed lookup falling back;
      - the card's requester;
      - the header.
  - Verification:
    - `make ui-check` (typecheck, 124 node and 69 render tests, build);
    - `make check` 4305 passed, 219 skipped, 11 expected failures (M35's);
    - `make check-docs` 0 problems;
    - all seven benchmark groups identical.

    No Python or Postgres code changed. Logs: `bench-results/m36-s3-*.txt`.
- S4: built 2026-12-05, reviewed and committed by the owner. Merged to `main` by
  fast-forward the same day; the public port waits for the owner.
  - Keycloak: the owner chose the private Keycloak. Public's container (`gawe-public-keycloak-1`)
    was stopped, not removed, and the private one started on 8080 and re-created after each
    realm change.
    - The realm file now holds a declarative user profile
      (`org.keycloak.userprofile.UserProfileProvider`): Keycloak 26.8's default attributes, with
      `firstName` and `lastName` editable by `admin` only.
    - The `profile` scope's full-name mapper already puts `name` in the ID token; no mapper was
      added.
  - Settled here:
    - **alice and bob now hold `default-roles-gawe`.** Imported users get no roles, so they
      couldn't use the account console at all, and a refused self-rename proved nothing. With
      the default roles, as in a real realm, the person's access token for the UI client also
      carries the `account` audience; the existing tests pass unchanged.
    - The self-rename test gets its token from Keycloak's own `account-console` client (public,
      PKCE), as a person's browser does. The UI client's token can't use the account API.
    - The live test's app is wired with `PostgresPeople`, as `main.py` does on Postgres.
    - T64 is under property I (the record people read is true).
  - Tests (`tests/live/test_oidc_keycloak.py`):
    - a rename by an admin shows in `/v1/me` and `/v1/people` at the next sign-in;
    - a person's own rename through the account API is refused with
      `error-user-attribute-read-only`. With the realm unlocked the same test fails ("Mallory"
      is stored), so it tests the lock (`bench-results/m36-s4-live-unlocked.txt`).
  - Docs: `docs/api.md` (`/v1/people`, the `me` fields, People and names with D6 and D8),
    `docs/oidc.md` (Names: Keycloak checked, Entra and Okta provisional; a limit),
    `keycloak/README.md`, `docs/demo-script.md`, `docs/roadmap.md` (the M36 row; the old user-id
    limit replaced; SCIM still a candidate) and threat row T64.
  - Manual check on the in-memory demo (`bench-results/m36-s4-manual.txt`): bob's rejection,
    made through the API, appeared on alice's run page without a reload as "Rejected by Bob
    (Careful Co., legal reviewer) · careful-bob@demo.example"; the audit page shows each actor's
    user id under the name, and the D6 line; the header shows alice's name. The OIDC page check
    wasn't run: it needs a database at 0015.
  - Verification:
    - `make test-oidc-live` 7 passed (5 before, 2 new), on throwaway schemas;
    - `make check` 4305 passed, 221 skipped (the two new live tests), 11 expected failures (M35's);
    - `make check-docs` 0 problems (460 references);
    - all seven benchmark groups identical to their baselines, `effects` included;
    - the dev database stayed at 0014; no test schemas left behind.

    No Python, SQL or UI code changed outside the live test. Logs: `bench-results/m36-s4-*.txt`.
