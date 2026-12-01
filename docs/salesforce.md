# Contract records in Salesforce (M31)

GAWE can keep contract review's contracts and ratings in a Salesforce org instead of its mock
contract system. This guide sets up a free Developer Edition org for it. GAWE refuses any org that
isn't a Developer Edition or sandbox, so this never touches production.

**What you do, and what GAWE does.** You create the org and do everything that needs its admin
login: deploying GAWE's fields and code, creating the app GAWE signs in through, and seeding the
demo contracts. GAWE only ever gets that app's client id and secret, in `.env`. With them it can:
- read contracts and the log of its own writes;
- write a contract's rating through one endpoint, which refuses if the contract changed since the
  approval.

It can't create, edit or delete anything else.

**Until you run the probes (step 8),** every rating write to Salesforce is prepare-only: GAWE
prepares it and hands it to a legal reviewer to do by hand. Signatures stay prepare-only in
Salesforce mode: the e-sign mock can't check a Salesforce contract in the same transaction. See
[m31-design.md](m31-design.md).

## What you need

- the steps in [demo-script.md](demo-script.md) up to a working `make check`;
- Node 22.6 or newer, for the Salesforce CLI;
- an email address for the Salesforce sign-up.

## 1. Sign up for a Developer Edition org

Go to https://developer.salesforce.com/signup and fill in the form. Salesforce describes the
Developer Edition as free and not expiring. Confirm the email and set a password: that's the
org's admin login, and it stays with you.

Find your org's address: in Salesforce, **Setup → My Domain**. It looks like
`https://<name>-dev-ed.develop.my.salesforce.com`. That's `GAWE_SF_INSTANCE_URL` below.

## 2. Install the Salesforce CLI and log in

```bash
npm install --global @salesforce/cli
```

```bash
sf org login web --alias gawe-dev --instance-url https://<name>-dev-ed.develop.my.salesforce.com
```

A browser window opens; log in with the admin login. The CLI keeps the session; GAWE never sees
it.

## 3. Deploy GAWE's fields, endpoint and permission set

From the repository's folder:

```bash
cd connectors/salesforce && sf project deploy start --source-dir force-app --target-org gawe-dev --test-level RunLocalTests; cd ../..
```

This adds:
- GAWE's fields on Contract;
- the `GAWE rating operation` object;
- the trigger that moves a contract's revision on every change;
- the rating endpoint, and a read-only endpoint that tells GAWE what kind of org this is;
- the `GAWE integration` permission set.

Salesforce runs the endpoint's Apex tests as part of the deploy, and the deploy fails if they
do. Keep the output: it's the first evidence the endpoint behaves as GAWE expects.

## 4. Give yourself access to GAWE's fields, and seed the demo contracts

Salesforce deploys new fields with no access for existing users, including you, so first assign
yourself the `GAWE admin` permission set:

```bash
sf org assign permset --name Gawe_Admin --target-org gawe-dev
```

It lets you read and edit GAWE's contract fields, except the revision, which only the trigger
moves, and read GAWE's operation log. Then seed:

```bash
sf apex run --file connectors/salesforce/scripts/seed.apex --target-org gawe-dev
```

It creates C-1001 to C-1004, the same contracts the mock starts with, under an account named
`GAWE demo customers`. Running it again updates the same contracts and leaves their ratings alone.

## 5. Create GAWE's integration user

In Salesforce, **Setup → Users → New User**:
- **User license:** Salesforce Integration. Developer Edition includes a few.
- **Profile:** Minimum Access - API Only Integrations.
- Any name and email; the username must be unique across Salesforce, for example
  `gawe-integration@<name>.dev`.

You don't need a password for this user: GAWE gets its token through the app in step 6, which
runs as this user. If the form offers to generate one and email it, untick that.

A Salesforce Integration user can't read standard objects such as Contract until it holds the
**Salesforce API Integration** permission set license. Give the user that license, then GAWE's
permission set, using the username you chose:

```bash
sf org assign permsetlicense --name SalesforceAPIIntegrationPsl --on-behalf-of gawe-integration@<your-org>.dev --target-org gawe-dev
```

```bash
sf org assign permset --name Gawe_Integration --on-behalf-of gawe-integration@<your-org>.dev --target-org gawe-dev
```

Replace `gawe-integration@<your-org>.dev` with the username, without angle brackets. If the second
command reports "Multiple errors", add `--json` to see them: "The user license doesn't allow the
permission: Read Contract" means the first command didn't run for that user.

## 6. Create the app GAWE signs in through

In Salesforce, **Setup → External Client App Manager → New External Client App**:
- **Name:** GAWE.
- **Enable OAuth.** **Callback URL:** `https://localhost/callback`. It's required, but GAWE
  doesn't use it.
- **OAuth scopes:** *Manage user data via APIs (api)* only.
- **Enable Client Credentials Flow.**

Save. Then, on the app's **Policies** tab, under the client credentials flow, set **Run As** to
the integration user from step 5. On the **Settings** tab, open **Consumer Key and Secret**: those
are `GAWE_SF_CLIENT_ID` and `GAWE_SF_CLIENT_SECRET`.

Salesforce's screens change between releases. If a name here doesn't match, look for the same
setting nearby: the client credentials flow and its run-as user are the parts that matter.

## 7. Tell GAWE, and check

Add to `.env`; never commit it:

```
GAWE_SF_INSTANCE_URL=https://<name>-dev-ed.develop.my.salesforce.com
GAWE_SF_CLIENT_ID=<consumer key>
GAWE_SF_CLIENT_SECRET=<consumer secret>
```

Then a read-only check with GAWE's own credential:

```bash
set -a; . ./.env; set +a; python -m gawe.connectors.salesforce check
```

It should print the org's address and type (`Developer Edition`), `C-1001: deal value 45000,
revision …`, and the four contracts. It writes nothing. GAWE refuses an org that reports any
other type unless it's a sandbox, whatever its address.

To run contract review against the org, also set `GAWE_CLM=salesforce`. Leave it unset for
everything else: the demo, the benchmarks and the tests use the mock.

## 8. Prove the guarantees, then try it in the UI

```bash
set -a; . ./.env; set +a; python -m bench connector-probes salesforce --record
```

This runs GAWE's guarantee probes against your org on C-1004, and puts its rating back. It
records which guarantees passed in `src/gawe/connectors/salesforce/proved.json`. GAWE declares only
those: a rating write that relies on one that didn't pass stays prepare-only. Rerun it after
changing anything in the org that touches contracts (validation rules, flows, other integrations).

Then run the packaged demo with its contracts in Salesforce:

```bash
set -a; . ./.env; set +a; GAWE_CLM=salesforce make demo
```

Open http://127.0.0.1:3000/demo. The scenes work as in [demo-script.md](demo-script.md), but each
rating GAWE writes lands on the contract in Salesforce, in **GAWE risk level** and **GAWE risk
summary** on the Contract record. To see a refusal, start the C-1001 scene and, while it waits
for Bob, change C-1001's **Deal value** in Salesforce (see below). When Bob approves, GAWE refuses the write
(`record_changed`), and the run shows which field changed. Signatures stay prepare-only.

To clear the demo's ratings afterwards, use **Undo** on each run, or remove the two GAWE risk
fields' values by hand in Salesforce.

**Seeing GAWE's fields in Salesforce.** Salesforce doesn't add newly deployed fields to a record's
page, so a Contract shows none of GAWE's fields until you add them: **Setup → Object Manager →
Contract → Page Layouts → Contract Layout**. Drag **GAWE contract id**, **Deal value**, **GAWE
risk level**, **GAWE risk summary** and **GAWE revision** into a section, and save. Or change a
contract from the terminal, which is what the refusal above needs:

```bash
sf data update record --sobject Contract --where "Gawe_Contract_Id__c='C-1001'" --values "Deal_Value__c=46000" --target-org gawe-dev
```

and back with `Deal_Value__c=45000` afterwards.

## Live tests

```bash
make test-live
```

Runs GAWE's connector against the org: reads, a rating written once per key, a refused write
after the contract moved, a restore, a dropped reply settled by reading back, a timeout before
sending, and two requests with one key at once. Then contract review end to end, with the
scripted demo model: C-1001's low rating approved, written, read back and undone; a write refused
after the contract changed; C-1002's signature only prepared. They write ratings to C-1001,
C-1002 and C-1004 through GAWE's endpoint, and put them back at the end. `make check` never runs
them.

## If something fails

| What you see | Likely cause | Fix |
|---|---|---|
| `GAWE only connects to Developer Edition or sandbox orgs` | `GAWE_SF_INSTANCE_URL` is a production or custom domain | use the `*.develop.my.salesforce.com` address from My Domain |
| `Salesforce refused: token_refused (status 400 …)` | the client credentials flow is off, the run-as user isn't set, or the key or secret is wrong | step 6; copy the key and secret again |
| `the org isn't ready: revision_missing` | the trigger isn't deployed | step 3 |
| `refusing this org: the org didn't say what it is …` | `GaweOrgEndpoint` isn't deployed, or the integration user can't call it | step 3, then step 5's permission set |
| `the org isn't ready: contract_not_found` | the contracts aren't seeded | step 4 |
| `contract_not_found` although step 4 ran | the org's sharing hides the contracts from the integration user (GAWE's permission set has no View All, to avoid View All on Account) | share the `GAWE demo customers` account with the integration user (Read Only), or set the org-wide default for Account to Public Read Only |
| `Salesforce refused: read_failed (status 403 …)` or `(status 400 …)` | the permission set isn't assigned to the run-as user | step 5 |
| the deploy fails on an Apex test | the endpoint or trigger doesn't behave as GAWE expects in this org | keep the output and stop: report it rather than working around it |

## Removing it

GAWE adds nothing outside the deployed metadata, the seeded account and contracts, the integration
user and the app. Deactivate the user and delete the app to cut GAWE off; delete the org itself
from its settings when you're done with it.
