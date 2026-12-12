# Local test realm (M32)

`gawe-realm.json` is imported by the `keycloak` service in `docker-compose.yml` (profile
`oidc`, started by `make oidc-dev`). Its passwords and client secrets are **public test
fixtures**: they are in this repository for anyone to read, and they are used nowhere else.

**They work wherever this realm is imported.** Nothing in the file limits them to one machine.
The `@dev.test` addresses don't either. The isolation comes from how the container is run:
- `docker-compose.yml` publishes Keycloak on `127.0.0.1:8080` only. Don't change that mapping,
  add a Compose override that publishes it elsewhere, or put a proxy in front of it.
- Docker Engine before 28.0 on Linux could let other hosts on the same network reach a port
  published only to 127.0.0.1. Use 28.0 or later there.
- Never import this realm into a shared, staging or production Keycloak, and never reuse its
  values there. `gawe-live-admin`'s secret can view and manage every user in the realm it is
  imported into.

The file holds no signing keys: each import makes its own, so tokens from one Keycloak don't
verify against another.

- **People:** `alice` (alice@dev.test), `bob` (bob@dev.test), `carol` (carol@dev.test) and
  `fiona` (fiona@dev.test), all with verified emails. Alice, bob and fiona match people in
  `scripts/seed_dev.sql`; carol is there to be invited. Their GAWE roles come from GAWE, not the
  realm: `make oidc-dev` makes alice a case manager and admin, bob a legal reviewer and security
  admin, and fiona a finance approver, and leaves carol uninvited. All hold the realm's default
  roles, as people in a real realm do, so they can use Keycloak's account console.
- **Names (M36):** the realm's user profile lets only an admin change `firstName` and `lastName`,
  which make up the `name` claim GAWE shows. A person's own change through the account console or
  its API is refused. The live tests check both a rename by an admin and a refused self-rename.
- **`gawe-ui`:** the UI's client. It uses the authorization code flow with PKCE S256 and has one
  callback, `http://localhost:3000/auth/callback/keycloak`.
- **`gawe-script-a`, `gawe-script-b`:** two scripts with service accounts. Their access tokens
  carry the `gawe-api` audience.
- **`gawe-live-admin`:** a service account allowed to view and manage users. The live tests use
  it to disable a person in Keycloak. It asks for the optional `kc-admin-api` scope,
  which Keycloak 26.8's admin API needs. That scope adds the admin API's audience to the token.

**Fixed IDs.** Each person and service account has an `id` in the file, so it keeps the same
ID, and so the same token `sub`, every time the container is recreated and the realm imported
again. GAWE knows people and scripts by issuer and subject once linked, and refuses a second
subject for someone already linked. Without fixed IDs, a recreated Keycloak gave everyone new
ones and locked them out. Don't remove the IDs, and give any new user or service account one.

The UI client's access tokens also carry `gawe-api` (and `account`, from the default roles). That lets the live tests show that a
person's access token is refused because it isn't a registered service, not because of its
audience.
