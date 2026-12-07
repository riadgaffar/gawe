# M37 build plan

Status: **Done 2026-12-06, merged to `main`.** Plan approved by the owner on 2026-12-05. S0–S7
are committed. It implements
D1–D10 in [m37-design.md](m37-design.md): D1–D9 approved by the owner on 2026-12-05 (rev 3), each
with the recommended option; rev 4, approved during the build, moved D2's check into the engine
and added D10, measuring coverage. No paid model calls; runs are driven by the scripted model.

## Working rules and verification

Work on the branch `contract-documents`, from `main` with the design and this plan in it. Do not
commit, stage or push; the owner reviews and commits each checkpoint.

**Migration 0016** adds `runs.document_ref` and the `document_attempts` table (D10). It's tested only on a throwaway database whose name
is checked before any Alembic call. The owner's dev database is never migrated unasked; its
version is recorded before and after each step that touches Postgres.

**The org.** As in M31, the owner does everything that uses the admin login: deploying metadata,
attaching files in the browser, running the seed. GAWE uses only its integration credential from
`.env`. Live tests and probes are skipped, not failed, without `GAWE_SF_*`, and every live call
goes through the production check. If the org isn't ready when a step needs it, that step's live
part waits and its offline part is reported alone.

Run S0–S7 in order and stop for owner review after each, with:
- the diff summary;
- the verification output, with a log in an ignored `bench-results/m37-sN-*.txt`;
- known limitations;
- a suggested one-line commit message.

If verification fails twice on the same step, stop and report. A change to approved semantics
needs a new owner decision; routine details may be settled here and recorded in this plan.

At each checkpoint run:
- `make check` and `make check-docs`;
- every benchmark group, identical to M36's: `bench scripted` (38), `bench integrity` (23, undo 4),
  `bench replay` (9), `bench record-changes` (18), `bench demo` (26), `bench effects` (32 cases,
  38 findings against `20261205T024050Z-effects`). A step that moves one stops and reports it
  first; the design expects none to move;
- `make ui-check` when the UI changes, and `make test-integration` (throwaway database) when
  Postgres code changes.

## S0. Can GAWE's credential read a contract's file? (D8, live, read-only)

The design makes this the first live check, before anything depends on it.
- The owner attaches a small text file to C-1004 in the browser.
- I run a read-only script from the session scratchpad with GAWE's integration credential: the
  production check, then the `ContentDocumentLink` query for C-1004, the latest `ContentVersion`'s
  metadata, and the `VersionData` download. It prints ids, sizes and a SHA-256, never the text.
- Nothing is written; nothing goes in the repo.

Outcomes:
- **All three work:** S5 reads files over REST as designed.
- **The query or download is refused:** stop and report. The design's fallback (a read-only Apex
  endpoint for the file reference, download still over REST) is a change to D8's detail, so it
  needs the owner's word before S5.

No commit (nothing changes in the repo). The result is recorded in this plan.

**Result (2026-12-05): all three work.** The owner attached a 70-byte text file to C-1004 in the
browser. With GAWE's integration credential, after the production check (Developer Edition):
the contract lookup, the `ContentDocumentLink` query (one link, share type `V`, visibility
`AllUsers`), the latest `ContentVersion` query (`TEXT`, v1) and the `VersionData` download all
succeeded; the downloaded bytes match Salesforce's MD5 checksum. No permission change was needed.
S5 reads files over REST as designed. Log: `bench-results/m37-s0-file-access.txt`. The test file
stays on C-1004 for now; S6's seed must account for it, or the owner removes it first, so C-1004
doesn't end up with two files and an ambiguous choice.

## S1. Turning files into text (D5, D6, D7: `gawe.core.documents`)

- **Dependencies:** `pypdf` and `defusedxml`, pinned in `pyproject.toml`.
- **Type detection** from leading bytes (PDF, zip for `.docx`, UTF-8 text); the extension and the
  label the source gives must agree (`document_type_mismatch`).
- **Limits** as D5: 10 MB file; `.docx` checked from the zip directory before unpacking (50 MB,
  2,000 parts) and again while unpacking; 500 PDF pages; 200,000 characters of text. Over any:
  refused with its code, never cut short.
- **The child process:** bytes on standard input; an empty environment; no inherited open files;
  an empty temporary folder as its working folder, removed afterwards; a 30 s wall-clock kill
  (`document_timeout`); on Linux, address-space (512 MB) and CPU (30 s) limits set before reading
  (`document_unreadable` when hit); at most two at a time per process (`extraction_busy`). macOS
  logs a warning; other platforms without the limits refuse when the source is on.
- **What counts as text** (D6): hidden text kept and counted; Word tracked changes read as
  accepted and flagged; comments, PDF annotations and form fields left out; headers and footers
  kept.
- **Image and sparse-text rules** (D6): PDF per-page image area from the content stream's
  placement; Word image groups by run of paragraphs with no text between them, against a quarter
  of the section's page size (`document_has_images`); PDF under 500 characters a page on average
  (`document_text_too_sparse`). Thresholds are named constants.
- **Encrypted** and **no text layer** refused (`document_encrypted`, `document_has_no_text`).
- **The result:** the text plus marks (hidden characters, tracked changes present, page count),
  counts and flags only.

Test files are generated by test helpers, not stored as binaries: PDFs written with pypdf's
low-level objects (a content stream with a standard font, images as XObjects); `.docx` written
with `zipfile`. Settled here if needed: if pypdf can't place images precisely enough for the
area tests, a hand-written PDF content stream is used instead. No new test dependency.

Tests: every hostile, image-bearing and isolation case in D7, including the full-page scan with
200 selectable characters (visible and hidden variants), tiled small images, the vector-outline
PDF refused as sparse, the 20-page Word contract with six separated figures accepted and the same
figures back to back refused, and logos accepted. Linux-only limit tests are skipped elsewhere
with the reason. Nothing is wired to an app yet; every benchmark stays identical.

Suggested commit: `feat(documents): extract text from PDF and Word in a limited child process`

**Built 2026-12-05** (uncommitted on `contract-documents`): `gawe.core.documents` (`__init__`,
`_child`, `_pdf`, `_docx`, `_text`); `pypdf>=7.2,<8` and `defusedxml>=0.7.1,<0.8` as runtime
dependencies, `types-defusedxml` for development; test helpers in `tests/fixtures/documents.py`;
tests in `tests/unit/test_documents.py` and `tests/adversarial/test_hostile_documents.py`.
Nothing is wired to an app.

Settled here:
- **Fixtures:** PDFs are written by hand, object by object, rather than with pypdf, so each test
  controls exactly what a page draws. pypdf is used only to encrypt one.
- **Measured areas** (added after the owner's review): eight tests check the walker's image
  area against areas worked out by hand in each test: one placed image, the same image three
  times, a 6×6 tile grid, an image rotated 30°, nested `cm` scaling with `q`/`Q` restoring it, a
  form with and without its own matrix, an inline image, and text and paths measuring nothing.
- **Codes:** a PDF over 500 pages, a `.docx` over its part count or unpacked size, and a content
  stream over 2,000,000 operations are all `document_too_large`; forms nested deeper than 8 are
  `document_unreadable`.
- **Word text** also includes footnotes and endnotes: they're part of the contract. Hidden text
  counts hidden runs, white text and text under one point, set directly or through a character
  or paragraph style (following `basedOn` up to ten steps).
- **VML images** whose size uses a unit GAWE can't convert refuse the file
  (`document_has_images`), rather than being ignored.
- **The child's answer** is checked for shape: anything else, including an unknown refusal code
  or text over the limit, is `document_unreadable` or `document_too_long`.
- **macOS** adds `__CF_USER_TEXT_ENCODING` to every process's environment; the environment test
  allows that one variable and nothing of GAWE's.

Verification:
- `make check`: 4378 passed, 222 skipped (one more than M36: the Linux-only memory test), 11
  expected failures; ruff and mypy clean. This run includes the measured-area tests.
  The new modules' coverage: `__init__` 97%, `_pdf` 93%, `_docx` 92%; `_child` runs only in the
  child, so the in-process coverage doesn't see it (the child tests exercise it).
- `make check-docs`: 460 references, 0 problems.
- Every benchmark group identical to M36's: scripted 38, integrity 23, undo 4, replay 9,
  record changes 18, demo 26, effects 32 (same as `20261205T024050Z-effects`).
- Logs: `bench-results/m37-s1-check.txt`, `bench-results/m37-s1-bench.txt`.

Limits found: the memory and CPU limits are tested only where they hold (Linux); on this Mac
the memory test is skipped. The image rules are tested on generated files only; real scans and
real Word files may draw images in ways the fixtures don't (S6 tries real files).

## S2. A document reference on the run (D3 storage, D9 API: shared)

- **`DocumentSource.fetch`** returns a `Document`: the text and a reference (system, document id,
  version id, SHA-256 of the bytes, byte size, file type) plus the S1 marks. IT access's ticket
  source returns the ticket id and its revision as the reference; its behaviour is otherwise
  unchanged.
- **The run** keeps `document_ref` (JSON, nullable): the memory store, the Postgres store and
  **migration 0016**. Set once at creation, never changed.
- **The run's start audit event** carries the reference (ids and hash, no text). The run view
  shows it and the marks.
- **The API:** the refusal codes in D9 reach the caller as fixed words; `extraction_busy` is
  HTTP 429; nothing echoes the file's name or text.

- **Document attempts** (D10): `document_attempts` in migration 0016 (tenant, contract id,
  outcome, code, run id, who, when), in the memory and Postgres stores, tenant-scoped. `start_run`
  records one row per eligible attempt, accepted or refused, after the caller is authorized and
  the request is well formed. Not recorded: `extraction_busy`, authentication failures, malformed
  requests and connector outages. Settled here: a source reports an outage with its own code
  (for example `source_unavailable`), distinct from the document codes, so the two can't be
  confused.
- **Telemetry:** an attempts counter labelled only by outcome and code.

Tests: the reference round-trips through both stores; IT access's runs carry their ticket
reference; the API's refusals for each code; no view, error or audit event carries document text
(T11's tests extended); an accepted and a refused attempt each recorded once with the right
fields and no file name or text; busy, unauthenticated, malformed and outage starts recorded
nowhere in coverage; another tenant's attempts never visible; the counter's labels bounded (no
ids); migration up, down and up on the throwaway database; schema checks for the new column and
table.

Suggested commit: `feat(runs): record which document version a run read, and every document attempt`

### S2 done (2026-12-05)

Settled here:
- **Every source returns a `Document`**, the text and its `DocumentRef`: system, document and
  version ids, the SHA-256 and size of the bytes, the file type and what extraction found (pages,
  hidden characters, whether that count is exact, tracked changes). The ticket system's version
  is the body's hash, since a ticket's text never changes after filing.
- **The reference** is set at creation, not updatable, and kept after the run's text is
  cleared. `run.created` carries it only when present, so every earlier payload keeps its shape.
  The engine refuses a reference without a `source_id`. Migration 0016's check requires an
  object with both ids, a 64-hex hash and a `source_id`.
- **Coverage codes** are the extraction codes except `extraction_busy`, plus
  `document_not_found`, `document_ambiguous` and `document_not_linked`. Not counted: busy,
  `source_unavailable`, `source_not_found` (the contract isn't there) and the ticket system's
  `source_unreadable`, which only ever means its database failed.
- **Attempts** are recorded after the request is checked (known profile, objective, a
  well-formed `source_id`, no upload): a refusal before the run exists, an acceptance just after.
  An uploaded run isn't a source attempt. In Postgres the rows are write-once (a trigger refuses
  updates and deletes), tenant-scoped through their foreign keys, and the app role may only read
  and insert them.
- **The counter** `gawe.document.attempts` has two labels: `outcome` (accepted, refused,
  not_counted) and `code` (`none` for accepted). A code that isn't plain lowercase words, or is
  over 40 characters, is labelled `other`, so no id can reach a label.
- **The run view** shows the reference as `source_version`, set only for a run from a source.
  Not `document`: an existing test holds that no run view has a field by that name, so nothing
  in a view can be mistaken for document text.
- **Busy** is HTTP 429 with `Retry-After: 5`; every other refusal is 422 with
  `source record unavailable: <code>`.

Verification:
- `make check`: 4425 passed, 226 skipped, 11 expected failures; ruff and mypy clean. The four
  new skips are the Postgres halves of the new store tests, which run below. Coverage:
  `document_attempts` 100%; `sources.file_document` isn't called until S3.
- Postgres, on a throwaway database (`gawe_m37s2`, its name checked before each Alembic call,
  dropped afterwards): migration 0016 up, down to 0015 (column and table gone) and up again;
  then `tests/integration` and `tests/contract`, including the new attempt-store and
  run-reference tests, all passed. `make test-integration` itself targets the dev database, so
  it wasn't used.
- `make test-schema`: 228 checks, including `tests/sql/test_documents.sql`.
- `make check-docs`: 460 references, 0 problems.
- Every benchmark group identical to M36's: scripted 38, integrity 23, undo 4, replay 9,
  record changes 18, demo 26, effects 32. The effects bench's helpdesk runs now carry a document
  reference, and their effects are unchanged.
- The dev database stayed at 0014 (before and after recorded).
- Logs: `bench-results/m37-s2-check.txt`, `m37-s2-bench.txt`, `m37-s2-db.txt`,
  `m37-s2-devdb-before.txt`, `m37-s2-devdb-after.txt`.

Limits found: attempts are recorded only through the API's `start_run`. A run started
another way (the CLI or a bench calling the engine directly) records no attempt; S3's coverage
report counts API starts only. The ticket system's `source_unreadable` stays out of coverage
because the mock only raises it for a database failure; a real ticket system that can't read one
ticket's text would need its own coverage code.


## S3. Contract review from the mock's documents (D1, D2, D3, D4, D7 mock)

- **`MockCLM` documents:** a document per contract with versions, links and the named-document
  field, in the contract database. Linking, unlinking, a new version or a change to the named
  field moves the contract's revision in the same transaction. The four samples become
  C-1001 to C-1004's documents (C-1004 gets a generated one). Test hooks for each change.
- **Choosing the file** (D4), shared by fetch and preparation: the named file, which must be
  linked (`document_not_linked`); else the only linked file; else `document_not_found` or
  `document_ambiguous`.
- **The source:** `GAWE_CONTRACT_DOCUMENTS=upload|source`, default `upload` with the mock.
  With `source` the profile has a `DocumentSource` and uploads are refused.
- **One contract per run** (D2), decided by the owner on 2026-12-05 before S3: the check lives in
  the engine, not in preparation or the tools. Every step, reads included, passes the
  orchestrator's policy evaluation with the trusted run record and its arguments resolved
  (references to earlier outputs filled in), before preparation, policy and the tool. There:
  - an app declares, per tool, which argument names the run's source record (`AppBundle`, e.g.
    `{"clm.get_contract": "contract_id", "crm.write_assessment": "contract_id", ...}`);
  - in a run with a source, a declared step whose argument isn't `run.source_id` fails with
    `wrong_contract` (contract review's name for the generic check) before anything is fetched
    or prepared. The value compared is the run's, never the model's;
  - startup refuses a declaration naming a tool the app doesn't have, or an argument not in
    that tool's schema; contract review declares every contract-bound tool, reads included;
  - IT access can adopt the same declaration later; it isn't changed in M37.

  This moves D2's check from "trusted preparation" (the design's words) to the step before it:
  the same rule, enforced earlier and for every step. Tests: the read path on its own (a run
  from C-1001 asking `get_contract` for C-1002 is refused and nothing is fetched), each write,
  a `$ref` resolving to another contract, a run without a source unaffected, and the declaration
  removed for one tool, which must fail that tool's test.
- **Preparation order** (D3): read the revision, then choose the file again and compare id and
  version with the run's reference (`document_changed`), in every contract-bound preparer.
- **Undo runs** (profile `undo`) have no source and are unchanged.

Tests: the ordering test (the hook fires between the two reads; swapping the order must fail it);
the new-version-before and after-preparation tests; the field moved to another linked file; a
second file making the choice ambiguous; the named file's link removed; a named file that isn't
linked; `wrong_contract` for each contract-bound tool and for the read; the mock with `upload`
exactly as today. A negative matrix: each check removed in turn (the order, rerunning the choice,
the link check, `wrong_contract`) fails a test. Every benchmark identical, since the default is
`upload`.

**The coverage report** (D10), first over the mock:
- the contract system lists the contracts it can see (`contract_ids()` on `ContractSystem`; the
  mock returns its contracts; Salesforce's comes in S5);
- `python -m gawe.admin coverage [--tenant T] [--since DATE]` joins that inventory with the
  attempts and with confirmed ratings: a rating step that executed and whose read-back
  confirmed the write. Per contract, the latest attempt and the latest confirmed rating as
  separate facts; unresolved and never-tried as D10 defines them; totals and the refusal rate
  with the same exclusions; a line saying it covers contracts visible to GAWE only.

Report tests: an older rating with a newer refusal shows both and counts as unresolved; a
refusal followed by a confirmed rating is resolved; an accepted document whose run was rejected,
or whose write was prepared but never confirmed, isn't a rating; a contract with no attempt is
never tried; the rate's denominator is eligible attempts only.

Suggested commit: `feat(contract-review): read the contract's own document from the contract system`

### S3 built (2026-12-05; uncommitted)

Settled here:
- **Mock files** live in `clm-records.sqlite3`: documents, immutable versions, links and a seed
  marker. The named-document field is `document_id` on the mock contract. Attach, replace,
  link, unlink, delete and naming changes move the affected contracts' revisions in the same
  transaction. A shared file moves every linked contract's revision. Samples seed lazily once;
  restarting doesn't reattach a file that was removed. C-1004 gets a generated text agreement.
- **Selection** is shared by fetch and preparation: the named linked file, else the sole link,
  else the fixed refusal code. The source uses S1's extractor through `file_document`, including
  PDF and Word. Unknown contracts and database outages stay out of document coverage.
- **Binding** is an app declaration (`source_arguments`, with the app's fixed mismatch code).
  The engine checks resolved arguments against the run before preparation or tool calls. Every
  contract-bound tool is declared, including reads and restore; uploads and source-less undo
  runs keep their behaviour. Startup validates the declarations against the tool schemas.
- **Preparation** reads the revision first, then selects and compares the document again. This
  check follows the run's stored source, even if new starts switch back to upload mode after a
  restart. The current start-form setting cannot weaken an existing run's binding.
- **Coverage** remains API-only for attempts, explicitly stated in the report. CLI, benches and
  uploads create no source-attempt rows. Confirmed ratings may come from any start path: the
  report requires a succeeded step, matching successful execution, and read-back agreement for
  its action and operation key, using the observation time rather than the run start time.
- `python -m gawe.admin coverage [--tenant T] [--since DATE]` reads the visible inventory and
  reports latest attempt and latest confirmed rating separately. With no tenant it reports
  every tenant separately. `--since` filters attempt totals, not latest facts or unresolved
  status. The rate is refused / (accepted + refused), or `n/a` with no eligible attempts.
  "Never tried" means no API source attempt; it can coexist with a rating from an upload.
- The report uses the configured mock inventory (`GAWE_DEMO_DIR`) and Postgres stores. It needs
  schema 0016; the dev database remains at 0014. Salesforce inventory is explicitly unavailable
  until S5. No migration or extraction threshold changed in S3.

Verification:
- Targeted source and coverage tests: 47 passed, 1 skipped (the Postgres case, run below).
- The negative matrix caught all seven mutations: swapped preparation reads, skipped
  reselection, skipped link membership, and each of the four source declarations removed.
- Postgres, on the checked throwaway `gawe_m37s3`: integration and contract tests, including
  the actual coverage command after a confirmed write and a refused start, 277 passed and
  1 skipped. The throwaway was removed; the dev database stayed at 0014 before and after.
- Every benchmark group identical to M36: scripted 38, integrity 23, undo 4, replay 9,
  record changes 18, demo 26, effects 32 (same as `20261205T024050Z-effects`).
- `make check`: 4472 passed, 227 skipped, 11 expected failures; ruff and mypy clean.
  The extra Postgres skip is exercised on the throwaway above.
- `make check-docs`: 460 references, 0 problems.
- Logs: `bench-results/m37-s3-check.txt`, `m37-s3-bench.txt`, `m37-s3-db.txt`,
  `m37-s3-negative.txt`, `m37-s3-docs.txt`.

Limits: coverage lists only the configured connector's visible contracts. Its current history
reader scans rating steps for each contract, suitable for the mock inventory; larger inventories
will need a batched query. Extraction limits and image rules remain S1's, tested here with
synthetic PDF and Word files; the real-file checks still belong to S6.

Suggested commit: `feat(contract-review): read the contract's own document from the contract system`

## S4. The UI (D9)

- The start form shows a contract id field instead of the file picker when the profile has a
  source, as IT access's ticket field does.
- The run view shows the document reference and the marks: hidden text, tracked changes.
- Refusal codes shown as fixed messages.

Tests: model and render tests for the form switch, the reference and the marks; no document text
anywhere in the rendered page.

Suggested commit: `feat(ui): start a contract review from a contract id and show the file it read`

**S4 built (2026-12-05).**

- Added authenticated `GET /v1/profile-inputs`, mapping each public profile to `source` or
  `upload`. The existing `/v1/profiles` response stays a list. The form uses this metadata;
  an old API's 404 uses the previous defaults, while an outage is reported rather than guessed.
- Source mode shows a required contract or ticket id and no document inputs. Upload mode keeps
  the text and file inputs. Changing profiles clears the previous input; source samples select
  a contract id without fetching the sample's text.
- The run view shows `source_version` through an explicit field list: system, document and
  version ids, type, size, hash and page count, plus hidden-text counts and tracked-change marks.
  Old runs without a reference have no document card. Neither document text nor file names are
  rendered. Contract runs are labelled as contracts, not tickets.
- Document refusals have fixed messages, including a generic message for unknown document
  codes. Busy starts give a retry message. No parser thresholds, policy rules, database schema
  or Salesforce code changed.

Verification:
- `make check`: **4,475 passed, 227 skipped, 11 xfailed**; ruff and mypy clean.
- `make ui-check`: type checking, **146 model tests, 80 render tests**, and production build passed.
- Every benchmark group is identical to its baseline.
- `make check-docs`: **460 references, 0 problems**.
- The first full check caught two missing route-inventory entries for `/v1/profile-inputs`.
  Both now classify it alongside `/v1/profiles`: read-only, for people. All 38 targeted route,
  control and source tests passed, followed by the full check above.

Logs: `bench-results/m37-s4-check.txt`, `m37-s4-ui.txt`, `m37-s4-bench.txt`,
`m37-s4-docs.txt`, `m37-s4-routes.txt` and `m37-s4-check-initial.txt`.

Limits: this step verifies the UI with model and render tests and a production build. Live
Salesforce documents and extraction marks from real files still belong to S6.

## S5. Salesforce, offline (D8)

- **Reading:** the links query, choosing the file (S3's rule over Salesforce's links and
  `Gawe_Document_Id__c`), the latest version's metadata, and the download over REST, stopped at
  10 MB while streaming whatever the reported size said.
- **Metadata** under `connectors/salesforce/`: the `Gawe_Document_Id__c` field; triggers on
  `ContentVersion` (after insert), `ContentDocumentLink` (after insert, after delete) and
  `ContentDocument` (before delete) that update every linked Contract, so its revision moves
  through the existing trigger; Apex tests for each; the permission set's read on the new field.
- **The probe** `document_bound` in `connector-probes salesforce`: a new file version, a link
  removed, a link added, the field moved to another linked file, the field pointed at another
  contract's file; each must move the revision, and a write prepared before it must be refused.
  Its result goes into `proved.json`.
- **Startup:** Salesforce mode refuses `GAWE_CONTRACT_DOCUMENTS=upload`, and refuses to start
  unless `document_bound` is proved.
- **The fake Salesforce** gains the file endpoints and the trigger behaviour.

- **Inventory:** `contract_ids()` for Salesforce, the Contracts with a GAWE id that GAWE's
  credential can query, so the coverage report works there too.

Tests: against the fake, each selection case, the streaming cap with a lying reported size, the
startup refusals, the inventory, and the probe's logic. Every benchmark identical.

Suggested commit: `feat(salesforce): read a contract's file and move its revision when the file changes`

### S5 built (2026-12-06; uncommitted)

Settled here, including the points from the owner's review of S3 and S4:
- **Choosing the file and downloading it are separate** (`ContractDocuments.choose` and
  `download`). Choosing reads ids, type, size and checksum, never the bytes; preparation calls
  only that, so checking a run's document in Salesforce costs three small queries, not a
  download. The fetch downloads the exact version it chose: a newer upload in between can't
  change what the run reads. The mock implements the same two calls.
- **Salesforce reading:** the Contract's record id and `Gawe_Document_Id__c`, its
  `ContentDocumentLink`s, the chosen file's latest `ContentVersion`, then `VersionData` over
  REST. The named field may hold the 15-character id an admin pastes; it is matched to the
  linked 18-character id. The download streams and stops past 10 MB whatever size the org
  reported (a size reported over the limit is refused before downloading), and the bytes must
  match the org's MD5.
- **Codes:** no contract is `source_not_found`. Anything about reaching or reading the org is
  `source_unavailable` and stays out of coverage: a refused query or download, a duplicate GAWE
  id, a checksum mismatch, and a file GAWE sees linked but whose version it can't read (a
  sharing setting, not a missing document).
- **A limit GAWE can't close:** a link the integration user can't see isn't returned at all, so
  a contract with a second file hidden from GAWE looks like it has one. Naming the file in
  `Gawe_Document_Id__c` is therefore required (see the changes below); a hidden named file is
  refused (`document_not_linked`). S6 checks the integration user sees the seeded links.
- **Metadata:**
  - the field `Gawe_Document_Id__c` (Text 18): the integration user reads it, the admin edits it;
  - `GaweDocumentRevisions` (without sharing) updates each affected Contract with no field
    changes, so the existing trigger moves its revision ("old plus one"). If that update fails,
    the file change fails with it;
  - triggers on `ContentVersion` (after insert), `ContentDocumentLink` (after insert, after
    delete) and `ContentDocument` (before delete). Renaming the file in the field is a Contract
    update, which already moves the revision;
  - Apex tests for each change, and that a file on another object moves nothing.
- **Seeding files:** `seed_files.apex`, generated from the same sample files the mock uses,
  attaches each sample to C-1001 to C-1004 once (by title) as `.txt` and names it in the field.
  So C-1004 reads its sample, not S0's test file, which stays linked.
- **The probe `document_bound`** runs on C-1004 (and puts a file on C-1003 for one case). For
  each change it binds the revision, makes the change, then checks the revision moved, a write
  bound to the old revision is refused, and nothing was logged. The changes: a new version, a
  file linked, the named file moved to it, that link removed, the field pointed at another
  contract's file, the named file deleted. It also checks the two "not linked" cases refuse.
  It removes its files and restores the field in a `finally` (see the changes below).
- **Who makes the probe's changes:** they need an admin's rights, so the probe takes a
  `FileChanges` object: the fake's own hooks offline. Without one, as in
  `python -m bench connector-probes salesforce` today, the probe is `not_tested`. So the
  command's result is not "all passed" until S6 supplies the owner's session, and nothing about
  documents is declared.
- **Startup:** with Salesforce, `GAWE_CONTRACT_DOCUMENTS` unset means source, `upload` is
  refused, and startup refuses unless the recorded proof has `document_bound: pass`, naming the
  probe. The current `proved.json` predates M37, so **Salesforce mode refuses to start until S6
  records a new proof.** The mock is unchanged: upload by default, its extractor started only in
  source mode.
- **Inventory and coverage:** `contract_ids()` lists the Contracts with a GAWE id GAWE can
  query. The report now runs for Salesforce too. Two changes from the review:
  - it needs `--tenant` when there's more than one tenant, since the contract system isn't
    divided by tenant (before, every tenant listed every contract, mostly as never tried);
  - a fourth status, "accepted, no confirmed rating since", for contracts whose document was
    read but whose rating wasn't confirmed after it (waiting, rejected, failed, unconfirmed).
- **Declarations:** a test fails if any contract review tool taking `contract_id` isn't declared
  for the one-contract check.
- **The fake** has record ids, files with versions, links (including hidden ones and unreadable
  files), the named field, the download, and the triggers' behaviour, switchable off
  path by path (`file_triggers`) so the probe can be shown to catch each one missing. Its ids now
  have unique first 15 characters, as Salesforce's do.
- **Existing tests:** the Salesforce desk tests start from C-1001's file with `document_bound`
  proved; "nothing proved" became "only documents proved" (writes still prepare-only). The
  threat model's T54 reference follows the rename.

Verification:
- `make check`, after the review changes: 4528 passed, 228 skipped (one more: the new Postgres
  coverage test, run below), 11 expected failures; ruff and mypy clean; `make ui-check` passes.
  Coverage: `salesforce/documents` 100%, `contract_documents` 100%, `probes` 97%, the fake 98%.
- Postgres, on the checked throwaway `gawe_m37s5` (removed afterwards): `tests/integration`
  and `tests/contract`, including the tenant rule through the real admin command: 278 passed,
  1 skipped. Migration 0016 down and up again cleanly.
  The dev database stayed at 0014 before and after.
- Every benchmark group identical to M36: scripted 38, integrity 23, undo 4, replay 9,
  record changes 18, demo 26, effects 32.
- `make check-docs`: 460 references, 0 problems (after the T54 rename).
- The seed script's file contents round-trip exactly to the sample files.
- Logs: `bench-results/m37-s5-check.txt`, `m37-s5-bench.txt`, `m37-s5-db.txt`.

Limits:
- Nothing here has run against the org. The triggers, the field and the seed script are proved
  only by their Apex tests once deployed (S6), and by the probe with the owner's session.
- `tests/live/test_salesforce_e2e.py` still starts runs from uploaded scene text. With
  Salesforce now source-only it can't run until S6 seeds the files and records the proof; S6
  moves it to source ids.
- The Apex changes (bulk and rollback tests, the test switch) haven't been compiled; Salesforce
  compiles them at S6's deploy.
- The coverage report scans rating history per contract; fine for the demo org, a batched query
  later for large inventories (as S3 noted).

Changed after the owner's review of S5 (2026-12-06):
- **The named field is required for Salesforce** (the owner's decision; design D4, rev 5). An
  empty `Gawe_Document_Id__c` is `document_not_named` when files are linked, so a file hidden
  from GAWE can't make a visible one look like the only one. A new coverage code; the UI explains
  it. The mock keeps the "only file" fallback.
- **The proof is bound to the org.** `GaweOrgEndpoint` returns the org id; `proved.json` records
  `org` (SHA-256 of the 15-character id, never the host) and `probe_version`
  (`gawe.salesforce.probes.v2`). A proof from another org, an older probe, or an org that
  doesn't return its id proves nothing, and startup refuses. Tested: a proof from org A refused
  in org B.
- **Probe cleanup:** files are tracked until their delete succeeds; each cleanup step (each
  delete, the field restore) runs on its own, so one failure doesn't skip the rest; anything
  left is a failing check naming what's left, for S6's standalone cleanup command. Tested with
  failed deletes and a failed field restore. The probe also refuses to change anything if the
  `FileChanges` target isn't GAWE's org (`file_changes_target_mismatch`).
- **Probe cases:** "an existing file linked" links a file already attached to C-1003, not a new
  upload; "the name cleared" checks the revision moves and the choice is refused.
- **The smoke check** (`python -m gawe.connectors.salesforce check`) lists each sample
  contract's file and whether the recorded proof applies, and exits 1 if any sample has no
  readable named file.
- **Trigger tests:** the fake switches each trigger path off on its own (`file_triggers` holds
  the deployed paths), and a test shows the probe catches each one missing alone. Apex gains
  bulk tests (150 contracts linked in one insert, then one new version and one delete; 100 files
  attached in one insert) and rollback tests: a `@TestVisible` switch makes the revision update
  fail, and the new version, the link and the delete are each rolled back.
- **S6 is now in executable order**, with the CLI driver, the standalone cleanup and the live
  tests' file cases specified (below).

## S6. Salesforce, live (D8)

Run in this order; each step needs the one before it. Decided by the owner on 2026-12-05,
following M31's split: the owner runs every step that uses the admin login, cleanup included;
GAWE only reads and attempts guarded writes with its integration credential. Everything that
changes the org takes the CLI org alias explicitly (`--target-org`, no default).

**First, the code S6 needs** (offline, tested against the fake before anything runs live):
- **The CLI driver**, a `FileChanges` that drives the `sf` CLI already signed in as the owner
  (`sf data create record`, `update record`, `delete record`). It takes `--target-org`, and
  before any change it reads that org's id (`sf org display --json`) and compares it with the
  org GAWE's credential reaches; on a mismatch it changes nothing
  (`file_changes_target_mismatch`, as the probe already checks). The token stays in the owner's
  CLI; GAWE's code never reads it. Tested with a stub `sf` binary on `PATH`.
- **A standalone cleanup command**, `python -m gawe.connectors.salesforce cleanup-files
  --target-org <alias>`, using `cleanup_probe_files`: deletes files with the probe's or the live
  tests' titles and puts C-1004's field back on its sample. The probe prints the leftovers and
  this command when its own cleanup didn't finish.
- **`connector-probes salesforce --target-org <alias>`** passes the CLI driver to the probe;
  without it the probe stays `not_tested`.
- **The live tests' owner commands**, `attach-test-file` and the same cleanup: attach a file to
  C-1004, set `Gawe_Document_Id__c` to it, and write a manifest (document id, version id,
  SHA-256, expected file type and outcome) for GAWE's live test to read.

**Then, live:**
1. **Deploy and run the Apex tests** (owner), from `connectors/salesforce` (the DX project):
   `sf project deploy start --source-dir force-app --target-org <alias> --test-level
   RunLocalTests`. `GaweDocumentRevisionsTest` (each change, bulk changes, a failed
   revision update rolling the file change back), `GaweOrgEndpointTest` (the org id) and M31's
   tests must pass, or nothing else runs.
2. **Seed** (owner), from `connectors/salesforce`: `sf apex run --target-org <alias> --file
   scripts/seed_files.apex`. Each sample attached once and named.
3. **Read-only check** (GAWE): `python -m gawe.connectors.salesforce check` exits 0: the org id
   is returned, all four samples have a named, readable file, and the recorded proof doesn't
   apply yet. It exits nonzero if any sample's file is missing, unnamed or unreadable.
4. **Probes and proof** (owner runs the command; GAWE's credential reads and attempts the
   guarded writes): `python -m bench connector-probes salesforce --record --target-org <alias>`.
   `proved.json` then records `document_bound: pass`, the org hash and the probe revision;
   `check` reports the proof applies. If cleanup left anything, the owner runs `cleanup-files`
   before going on.
5. **Source-based live tests** (`make test-live`). `tests/live/test_salesforce_e2e.py` moves
   from uploaded scene text to source ids. For each file case: the owner's `attach-test-file`
   attaches it and names it; the test starts a review of C-1004 from the source and asserts the
   run's document reference has the manifest's document and version ids, SHA-256 and file type,
   then the expected outcome; the owner's cleanup restores the field to the sample, removes the
   file and puts C-1004's rating back, in a `finally` and on its own. Cases:
   - a generated PDF and a generated `.docx`: read, rated end to end with the scripted model;
   - owner-supplied real files, not committed:
     - a plain scan: refused, `document_has_no_text`;
     - a scan with an OCR text layer: refused, `document_has_images`;
     - a Word-produced file with hidden text and unresolved tracked changes: read, with the
       hidden-text count and the tracked-changes mark on the run.
   An outcome other than expected is recorded as a finding with the file's type and size, not
   by changing a threshold here (threshold changes follow the rule under "Open points").
6. **Browser check** (owner): replace C-1001's file in Salesforce and confirm a prepared rating
   is refused.

### S6 code built (2026-12-06; uncommitted, nothing run live yet)

- **`SfCliFiles`** (`gawe.connectors.salesforce.sf_cli`): every probe and live-test file change
  through the owner's `sf` session. Reads with `sf data query --json`; changes with `sf api
  request rest --json` against the standard sObject endpoints (body in a temp file, removed
  after). `--target-org` is required and checked as an alias; ids are checked before they go
  into a query or path; a REST error body is a failure. The org id comes from a query on
  `Organization`, not `sf org display`, so no command prints the token.
- **`checked_files`**: the cleanup command and the live-file script compare the `sf` org with
  GAWE's before any change; the probe already did. An `sf` failure mid-probe is a probe error
  (`sf_cli: ...`), and the files are still put back.
- **`python -m gawe.connectors.salesforce cleanup-files --target-org <alias>`**: deletes probe
  and live-test files on C-1003 and C-1004 and puts C-1004's sample back; exits 1 with what it
  couldn't do. `connector-probes` prints its leftovers and this command.
- **`python -m bench connector-probes salesforce --record --target-org <alias>`** runs
  `document_bound` through the driver; without `--target-org` it stays `not_tested`.
- **`make live-files ARGS="--target-org <alias> [--scan F] [--ocr-scan F] [--word F]"`**
  (`scripts/sf_live_files.py`) replaces the planned `attach-test-file`: one command per run that
  attaches each file, names it, writes the manifest, runs `tests/live/test_salesforce_files.py`
  and restores C-1004 in a `finally`. Generated cases: a text PDF and a `.docx`.
- **Changed from the plan:** the file cases check that GAWE chooses, downloads and extracts (or
  refuses) exactly the attached version; they don't rate. The scripted demo model answers only
  for each scene's own sample text, so a rating from an arbitrary file isn't possible with it.
  The rating path is covered by `test_salesforce_e2e.py`, now started from contract ids and
  checking the run read the seeded sample's hash, and by the browser check.
- **Tests:** a stub runner answers the driver's exact `sf` commands from the fake org, so the
  probe, the cleanup and the live-file script run through the real driver offline: the probe
  passes, a session in another org changes nothing, a failed change still leaves the files as
  found, every command names the alias. `run_sf` is tested against a stub `sf` on `PATH`.
- **Not proved until live:** that a `ContentVersion` created this way gets the file type GAWE
  expects.

### S6 live (2026-12-06)

1. Deploy from `connectors/salesforce`: succeeded, 18 Apex tests passed, 0 failed (11 in
   `GaweDocumentRevisionsTest`, bulk and rollback included).
2. `seed_files.apex`: ran.
3. `check`: exit 0; all four samples named and readable, sizes equal to the sample files.
4. Probes, first run: the four write guarantees passed; `document_bound` failed on its first
   change. Finding: `sf api request rest --json` (CLI 2.159.7) reports `{statusCode, headers,
   body}`, not the bare body, so the driver didn't see the create's id. The upload had worked,
   leaving one untracked probe file on C-1004 (field unchanged, C-1003 clean). Fixed: the
   driver reads that envelope (a status outside 2xx fails, with Salesforce's error codes), and
   the probe's own cleanup also deletes probe-titled files it never got an id for. Tested with
   a create whose reply can't be read. `proved.json` from this run records `document_bound:
   fail`, so Salesforce mode refuses until the rerun.
5. `cleanup-files` couldn't delete that file: `sf api request rest` refuses any non-GET
   request without a body ("No 'mode' found in 'body' entry"), a DELETE included. Fixed: deletes
   go through `sf data delete record`, which reports Salesforce's save result. Cleanup leftovers
   now say what failed, not only the error's type. The rerun of `cleanup-files` removed it.
6. Probes, second run (`20261206T203620Z-connector-probes`, recorded): all five guarantees
   pass; `document_bound` 25 of 25 checks, no cleanup left. `proved.json` records the org hash
   (no host) and `gawe.salesforce.probes.v2`; `check` reports the proof applies. C-1004 is
   back to its sample and S0's file, C-1003 to its sample.
7. `make test-live`: 13 passed (8 M31 tests, 5 end to end now started from contract ids and
   checking the run read each sample's hash), 9 skipped (Keycloak, and the file test outside
   its script).
8. `make live-files`, generated cases: the text PDF and the `.docx` each attached, named,
   chosen, downloaded and read with the attached version's ids, hash, size and type; C-1004
   left as found.
9. `make live-files` with the owner's files (`.demo-data/m37_test_files`, git-ignored): a
   `.docx` with a hidden sentence and unaccepted tracked changes was read with the hidden-text
   count and the tracked-changes mark; an image-only PDF was refused `document_has_no_text`.
   4 of 4 as expected, C-1004 left as found. **Limit:** both were generated (python-docx; an
   image embedded in a PDF), not made in Word or by a scanner, and no OCR file was available.
   So extraction of files from real authoring tools, scanners and OCR remains proved only by
   generated files; the threat model (S7) says so.
10. Browser check, getting the demo to start against Salesforce (`GAWE_CLM=salesforce make
    demo`). Three findings, the first two fixed:
    - the Demo page's scene buttons always uploaded the sample text, which Salesforce mode
      refuses. They now ask the API how contract review takes its document
      (`/v1/profile-inputs`) and, from a source, start from the scene's contract id
      (`sceneInput`, tested);
    - the memory demo's pre-built tamper fixture built its scratch run with the configured
      contract system, so with `GAWE_CLM=salesforce` it would have read and rated the real
      C-1004 (it failed at the refused upload first, so nothing was written). It now names its
      own mock contract system and uploads; a test fails without the fix;
    - not fixed: the demo inherits `.env`'s M32 sign-in settings (`GAWE_AUTH=oidc`), which the
      memory demo can't use. The owner unsets `GAWE_AUTH GAWE_STORE GAWE_OIDC_PROVIDERS` for the
      run. The demo could clear them itself; a separate fix.
11. Browser check, done (2026-12-06, the owner asked Claude to run it). Careful's C-1001 review
    read C-1001's file from Salesforce (version `068…83h`, the sample's hash) and paused for
    Bob, bound to revision 27. A new version of the same file, same bytes, was uploaded
    through the owner's `sf` session (the owner allowed this one admin change), and the
    revision moved to 28. Bob approved; the write was refused `record_changed`, nothing was
    sent, and C-1001's rating in Salesforce stayed empty. C-1001 now names the new version,
    with the sample's exact bytes, so nothing needed restoring.
    **Finding, fixed after (owner's request):** the refusal page compared only the captured
    fields (deal value "Unchanged"), so it didn't say what moved the revision. Here it was the
    file: the run read version `…83h` and the contract now pointed at `…AlS`. Now the
    contract's refusal observer also reads, once and after the refusal, which file the run's
    contract points at (`DocumentBinding.current`: ids only, never a download) and saves it
    with the refusal's evidence (`RefusalDiagnostic.document`, optional, so saved evidence
    from before still reads). The API's record evidence gains `document` (changed, unchanged,
    or unavailable with the refusal code), and the refusal card shows "The contract's file":
    what the run read beside what the contract pointed at after the refusal. Only for runs
    that read a file from the contract system; an upload has nothing to compare. Tests: a new
    version (changed), a deal value edit (file unchanged, the field says why), the name
    cleared (unavailable, `document_not_named`), no download, uploads without it, and the
    card's model and rendering. Rechecked in the browser the same way (owner's OK for a second
    `sf` new version, same bytes): the refusal card showed "The contract's file changed after
    this run read it", version `…AlS` read against `…C1K` after the refusal, above the
    unchanged deal value.

Verification after S6 (2026-12-06, all uncommitted changes included):
- `make check`: 4554 passed, 231 skipped, 11 expected failures; ruff and mypy clean.
  `make ui-check`: 151 and 81 tests passed, build clean.
- Postgres on the checked throwaway `gawe_m37s5` (removed): `tests/integration` and
  `tests/contract` passed, migration 0016 down and up; the dev database stayed at 0014.
- Every benchmark group identical: scripted 38, integrity 23, undo 4, replay 9, record
  changes 18, demo 26, effects 32. `make check-docs`: 0 problems.
- Logs: `bench-results/m37-s6-check.txt`, `m37-s6-db.txt`; the probe runs
  `20261206T203026Z` (failed, driver bug) and `20261206T203620Z` (recorded).

Left for S7 or later: the real-tool files (Word, a scanner, OCR) remain unproved; the demo
inheriting `.env`'s OIDC settings; `docs/salesforce.md` for the field, the triggers, the probe
with `--target-org`, `cleanup-files` and `make live-files`.

Suggested commit: `feat(salesforce): prove documents are bound to the contract's revision`

## S7. Docs and close

- **Threat model:** T31's limit closes; new rows for hostile files (resource limits only), the
  extraction child not being a security boundary, hidden text, image content and sparse text,
  the wrong file and the wrong contract, each naming its tests; the "Not covered yet" line on
  parsing changes.
- **`docs/salesforce.md`:** the new field, the triggers, attaching a file, the probe.
- **`docs/api.md`:** `source_id` for contract review, the run's document reference, the refusal
  codes.
- **Coverage:** how to run the report and read it, what it leaves out (contracts GAWE can't see;
  busy, malformed and outage starts), and that "rated" means a confirmed write.
- **Deployment notes:** running extraction under its own user or in a sandbox, as the design's
  limits say.
- **Roadmap:** the M37 row and the Next text; both completion records in the design and this
  plan.

### S7 done (2026-12-06)

- **Threat model:** T31's limit now says the revision covers the contract's file when the run
  read it from the contract system (an upload is still bound to nothing). New rows: T65 hostile
  files (resource limits only), T66 the extraction child isn't a security boundary, T67 text a
  person can't see, T68 terms extraction can't see (images, scans, sparse text), T69 the wrong
  file, T70 the wrong contract, each naming its tests. T11 names the document-text tests. "Not
  covered yet" now lists OCR, one file per contract and a parsing sandbox.
- **`docs/api.md`:** `GET /v1/profile-inputs`; a new section, Contract documents from the
  contract system: starting from `source_id`, which file, every refusal code, `source_version`,
  `document_changed` and `wrong_contract`, the record evidence `document` field, Coverage (the
  command, `--tenant`, statuses, what's left out, "rated" means a confirmed write) and Running
  extraction (the child's limits, not a boundary, its own user or a sandbox, macOS).
- **`docs/salesforce.md`:** the field and triggers in the deploy, `seed_files.apex`, the check's
  file output, probes with `--target-org`, `cleanup-files`, the file-change refusal in the demo,
  the demo's OIDC workaround, a Contract files section, `make live-files`, and five new failure
  rows.
- **README:** the Salesforce paragraph says reviews read the contract's own file.
- **Roadmap:** the M37 row, the Next text, and known limits (uploads, the child, the org proof,
  the demo's OIDC settings).
- **Code:** the startup refusal without a `document_bound` proof now names `--target-org`;
  without it the probe can't pass.
- Known limits recorded: real Word, scanner and OCR files unproved; the demo inherits `.env`'s
  OIDC settings (unfixed).

Verification after S7 (2026-12-06): `make check` 4554 passed, 231 skipped, 11 expected failures,
ruff and mypy clean; `make check-docs` 528 references, 0 problems; every benchmark group
identical (scripted 38, integrity 23, undo 4, replay 9, record changes 18, demo 26, effects 32).
No UI or Postgres change in S7. Logs: `bench-results/m37-s7-check.txt`, `m37-s7-bench.txt`.

After the merge (2026-12-06): the demo's OIDC finding is fixed. `python -m gawe.demo run` now
gives the API `GAWE_AUTH=tokens` and leaves out every `GAWE_OIDC_*` setting, so a demo started
after sourcing `.env` starts, and no provider secret reaches it
(`tests/unit/test_demo_launcher.py::test_the_oidc_sign_in_from_env_is_left_out`, which fails
without the fix).

Suggested commit: `docs: record M37`

## Open points, settled by the owner on 2026-12-05

- **How `get_contract` sees the run (S3):** the engine checks the source argument before
  preparation, for every step; see S3.
- **Image-placement fixtures (S1):** hand-written PDFs, plus tests that measure the walker's
  image area against areas worked out independently in each test (one placed image, the same
  image drawn three times, a tile grid, a rotated image, nested scaling, a form with its own
  matrix, an inline image). No test-only dependency was needed.
- **Who runs the live tests that attach files (S6):** the owner, for everything needing admin
  rights, cleanup included; GAWE reads and attempts guarded writes; see S6.
- **Threshold changes:** each records here the old and new values, the reason and the test
  files behind it, and reruns the hostile-document tests. A change that makes a check less
  strict changes what incomplete documents may pass, so it also updates the design's limits
  (section 6) in the same change.
