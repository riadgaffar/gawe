# Contract records in Salesforce (M31, M37)

GAWE can keep contract review's contracts, their files and ratings in a Salesforce org instead of
its mock contract system. This guide sets up a free Developer Edition org for it. GAWE refuses any org that
isn't a Developer Edition or sandbox, so this never touches production.

**What you do, and what GAWE does.** You create the org and do everything that needs its admin
login: deploying GAWE's fields and code, creating the app GAWE signs in through, and seeding the
demo contracts. GAWE only ever gets that app's client id and secret, in `.env`. With them it can:
- read contracts and the log of its own writes;
- read the file each contract names as its document (M37), and only files its user can see;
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
- GAWE's fields on Contract, including **GAWE document id** (`Gawe_Document_Id__c`), which names
  the contract's file;
- the `GAWE rating operation` object;
- the trigger that moves a contract's revision on every change, and three more (M37) that move
  it on every change to its files: a new version, a file linked or unlinked, a file deleted;
- the rating endpoint, and a read-only endpoint that tells GAWE what kind of org this is;
- the `GAWE integration` permission set.

Salesforce runs the endpoint's and triggers' Apex tests as part of the deploy, and the deploy fails
if they do. Run it from `connectors/salesforce`, as above: from the repository's root `sf` says
it isn't a Salesforce DX project. Keep the output: it's the first evidence the endpoint behaves as GAWE expects.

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

Then attach each contract's file:

```bash
sf apex run --file connectors/salesforce/scripts/seed_files.apex --target-org gawe-dev
```

It attaches contract review's four sample documents as text files titled `GAWE sample C-100x`,
and names each in **GAWE document id**. Running it again attaches nothing new.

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
revision …`, the four contracts, each contract's named file (ids, type and size, never the
content) and whether the recorded proof applies to this org. It writes nothing, and exits
nonzero if anything GAWE needs is missing. GAWE refuses an org that reports any
other type unless it's a sandbox, whatever its address.

To run contract review against the org, also set `GAWE_CLM=salesforce`. Leave it unset for
everything else: the demo, the benchmarks and the tests use the mock. In Salesforce mode contract
review always reads the contract's own file: runs start from a contract id, uploads are refused,
and `GAWE_CONTRACT_DOCUMENTS=upload` refuses to start.

## 8. Prove the guarantees, then try it in the UI

```bash
set -a; . ./.env; set +a; python -m bench connector-probes salesforce --record --target-org gawe-dev
```

This runs GAWE's guarantee probes against your org on C-1004, and puts its rating back. It
records which guarantees passed in `src/gawe/connectors/salesforce/proved.json`. GAWE declares only
those: a rating write that relies on one that didn't pass stays prepare-only. Rerun it after
changing anything in the org that touches contracts or their files (validation rules, flows,
triggers, other integrations).

`document_bound` (M37) checks that every change to a contract's files moves its revision. It needs
changes GAWE's own user can't make (attaching files, new versions, links, deletes, the named
field), so it makes them through your `sf` session, in the org `--target-org` names. It checks
first that this is the org GAWE's credential reaches, and changes nothing if not. It works on
C-1003 and C-1004 and puts their files back. Without `--target-org` it's `not_tested`, and
**Salesforce mode refuses to start** until it passes. The proof counts only in the org it was
recorded in (by a hash of the org id; the host isn't stored) and for this probe version.

If a probe stops partway, it prints what it couldn't put back and this command, which deletes
every probe and live-test file on C-1003 and C-1004 and names C-1004's sample file again:

```bash
set -a; . ./.env; set +a; python -m gawe.connectors.salesforce cleanup-files --target-org gawe-dev
```

Then run the packaged demo with its contracts in Salesforce:

```bash
set -a; . ./.env; set +a; GAWE_CLM=salesforce make demo
```

Open http://127.0.0.1:3000/demo. The scenes work as in [demo-script.md](demo-script.md), but each
rating GAWE writes lands on the contract in Salesforce, in **GAWE risk level** and **GAWE risk
summary** on the Contract record. To see a refusal, start the C-1001 scene and, while it waits
for Bob, change C-1001's **Deal value** in Salesforce (see below). When Bob approves, GAWE refuses the write
(`record_changed`), and the run shows which field changed. Signatures stay prepare-only.

To see a refusal caused by the file instead, upload a new version of C-1001's file while the run
waits for Bob (on the contract's **Files** list, **Upload New Version**, with the same file). The
revision moves, Bob's approval is refused with `record_changed`, and the run's refusal card shows
"The contract's file": the version the run read beside the one the contract points at now.

To clear the demo's ratings afterwards, use **Undo** on each run, or remove the two GAWE risk
fields' values by hand in Salesforce.

The demo itself (`make demo`) uses the memory store and token sign-in. If your `.env` sets the
OIDC sign-in from [oidc.md](oidc.md), unset `GAWE_AUTH`, `GAWE_STORE` and `GAWE_OIDC_PROVIDERS`
for the demo run; the demo doesn't do it for you yet.

## Contract files (M37)

Each contract's document is a Salesforce File linked to the contract and named in **GAWE
document id**. To give a contract a file:
1. On the contract, **Files → Upload Files**, and pick a PDF with a text layer, a `.docx`, or a
   text or Markdown file. The upload links it to the contract.
2. Copy the file's id (`069…`, in the file's address) into the contract's **GAWE document id**.
   Add the field to the page layout first, as below.

GAWE reads that file's latest version. A contract with files but none named is refused
(`document_not_named`), even with one file: otherwise a file GAWE's user can't see could change
which one is the contract. A named file that isn't linked, or that GAWE's user can't see, is
refused (`document_not_linked`). Every change to the file or the field moves the contract's
revision, so an approval given before the change can't be used after it. The run shows which
version it read, its hash, and whether the file has hidden text or unaccepted tracked changes.
Scans, image-heavy files and encrypted PDFs are refused; there's no OCR. [api.md](api.md#contract-documents-from-the-contract-system-m37)
lists every refusal code, the coverage report and how to run extraction safely.

Something has to set **GAWE document id** in a real org: a person, or a flow you write. GAWE
doesn't guess.

**Seeing GAWE's fields in Salesforce.** Salesforce doesn't add newly deployed fields to a record's
page, so a Contract shows none of GAWE's fields until you add them: **Setup → Object Manager →
Contract → Page Layouts → Contract Layout**. Drag **GAWE contract id**, **Deal value**, **GAWE
risk level**, **GAWE risk summary**, **GAWE revision** and **GAWE document id** into a section,
and save. Or change a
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
sending, and two requests with one key at once. Then contract review end to end, started from
contract ids, with the scripted demo model: C-1001's low rating approved, written, read back and undone; a write refused
after the contract changed; C-1002's signature only prepared. They write ratings to C-1001,
C-1002 and C-1004 through GAWE's endpoint, and put them back at the end. `make check` never runs
them.

To check that GAWE reads exactly the file a person attached, run:

```bash
set -a; . ./.env; set +a; make live-files ARGS="--target-org gawe-dev"
```

For each case it attaches a file to C-1004 through your `sf` session, names it, runs
`tests/live/test_salesforce_files.py` with GAWE's credential (choose, download, read or refuse,
and compare the ids, hash, size and type), then names C-1004's sample again and deletes the file.
The generated cases are a text PDF and a `.docx`. Add your own files with `--scan F` (a scan
with no text layer: expected `document_has_no_text`), `--ocr-scan F` (a scan with an OCR text
layer: expected `document_has_images`) and `--word F` (a `.docx` saved by Word with hidden text
and tracked changes: expected read, with both marks). Your files aren't copied into the
repository, and nothing prints their content. Leftovers are printed with the `cleanup-files`
command.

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
| `refusing to start: the connector probe document_bound hasn't passed for this org` | the probes ran without `--target-org`, in another org, or before M37's triggers were deployed | step 3, then step 8 with `--target-org` |
| `file_changes_target_mismatch`, or `--target-org … isn't the org GAWE's credential reaches` | the `sf` alias points at another org | `sf org list`, and pass the alias of the org in `GAWE_SF_INSTANCE_URL` |
| `not a valid Salesforce DX project` on deploy | the deploy ran from the repository's root | run it from `connectors/salesforce`, as in step 3 |
| a run refused with `document_not_named` | the contract's **GAWE document id** is empty | name the file (Contract files, above), or rerun `seed_files.apex` for the samples |
| a run refused with `document_not_linked` | the named file isn't linked to the contract, or GAWE's user can't see it | link it on the contract's **Files** list; check the file's sharing |
| the deploy fails on an Apex test | the endpoint or trigger doesn't behave as GAWE expects in this org | keep the output and stop: report it rather than working around it |

## Removing it

GAWE adds nothing outside the deployed metadata, the seeded account and contracts, the integration
user and the app. Deactivate the user and delete the app to cut GAWE off; delete the org itself
from its settings when you're done with it.
