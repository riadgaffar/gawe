# M37 design: Contract documents from the system of record

Status: **Done 2026-12-06, merged to `main`.** Built as designed through rev 5, in [m37-plan.md](m37-plan.md) S0–S7;
the roadmap's M37 row has the numbers. What the build found is under section 6's last items.

**Approved 2026-12-05** (rev 3 with the third review's two clarifications: the ordering
test, Word image grouping). D1–D9 as recommended, the two new dependencies, the name M37, and the
owner running every step that uses the org's admin login. **Rev 4 (2026-12-05), owner-approved
during the build:** D2's check moved into the engine, before preparation (decided before S3), and
D10, measuring coverage, added while migration 0016 is still unshipped. S1 is built. **Rev 5
(2026-12-06), owner's review of S5:** Salesforce requires `Gawe_Document_Id__c` (D4), and the
proof is bound to the org and the probe revision (D8). Rev 2 folded
in the owner's
review: the order of checks in preparation (D3), the named file must be linked (D4), partly
scanned files (D6), what the parser's isolation enforces (D5), and one rule for Salesforce
without proof (D1, D8). Rev 3 folds in the second review: preparation reruns the file choice
(D3), the scan rule goes by image area whatever the text (D6), the child's security boundary is
stated as it is (D5), and the second revision read is dropped (D3). No paid model runs are
needed: runs are driven by the scripted model. Live steps use the owner's Developer Edition org from M31.

## 1. Purpose and boundaries

Contract review reads the document a person uploads when they start a run. Nothing checks that the
upload is the contract the run then rates. Someone can start "review C-1002" with C-1001's text,
or with an old draft, and the rating lands on C-1002's record. M31 made this sharper: the rating
now goes to a real Salesforce contract, while the text still comes from a file on someone's
laptop. The threat model already names the gap (T31): "The revision binds the system's record at
policy time, not the uploaded document."

In real use the document lives with the contract. In Salesforce it's a file attached to the
Contract record, usually a PDF or Word file. M37 makes GAWE fetch that file itself, ties the run to
that one contract and that one file version, and refuses the write if either changed.

**In scope:**
- contract review reads its document from the contract system, the way IT access reads a ticket;
- a run started from a contract can act only on that contract;
- the run records which file version it read, and a write is refused if the file changed since;
- PDF (text layer) and Word (`.docx`) files, turned into text inside GAWE under strict limits;
- Salesforce: finding the contract's file, reading it with GAWE's own credential, and moving the
  contract's revision when its file changes;
- the mock contract system gets documents too, so all of this is tested offline.

**Out of scope:**
- scanned PDFs and OCR (refused, with a reason);
- other file types (spreadsheets, images, `.doc`, `.rtf`);
- reading several files per contract (amendments, schedules);
- finding new or changed contracts automatically (a run still starts from a person or script);
- DocuSign, SharePoint or other document stores;
- the IT access and event replay apps, which keep what they have.

The shared parts are written for any app (section 4). Contract review in Salesforce is the first
user.

## 2. What exists

- **Uploads.** `POST /v1/runs` takes `document`, up to 200,000 characters of text. The UI accepts
  text and Markdown files. The threat model's "Not covered yet" says PDF and Word parsing is out
  of scope "because file parsing is its own attack surface". M37 changes that decision (D5).
- **Sources.** Since M16c a profile can name a `DocumentSource`. Its runs take a `source_id`
  instead of an upload, and the server fetches the text in the caller's tenant (`start_run` in
  `gawe/api/service.py`). IT access uses it for tickets: the run keeps `source_id` (migration
  0008), and preparation reads the ticket again by that id (T36). Contract review has no source.
- **The Reader.** It reads the document in quarantine and returns bounded findings. The planner
  never sees the text (T1, T2). The document is dropped once it's read; the run keeps no copy.
  What M37 adds doesn't change any of this.
- **Revisions.** A contract write is bound to the contract's revision at preparation and refused
  if it moved (M16b, T31). In Salesforce the `GaweContractRevision` trigger moves it on every
  update of the Contract record. Attaching or replacing a file doesn't update the Contract, so
  today it doesn't move the revision.
- **Salesforce access.** GAWE's integration user reads the Contract fields with SOQL and writes
  only through the Apex endpoint (M31 D5). It has never read a file. Files in Salesforce are
  shared through the records they're linked to, so it should see files on contracts it can see.
  This isn't proved yet (D8).

## 3. Decisions for the owner

### D1. Where contract review gets its document

| Option | Assessment |
|---|---|
| **A. From the contract system whenever it has documents; uploads stay for the mock by default (recommended)** | In Salesforce mode the profile has a source: runs take `source_id` (the contract id, e.g. `C-1001`) and an upload is refused, as for IT access. The mock gets documents too (the four samples), but keeps uploads by default so the demo, the benchmarks and every existing test stay as they are. A setting, `GAWE_CONTRACT_DOCUMENTS=upload|source`, turns the source on for the mock in tests and the demo when wanted. Salesforce mode has no upload path: startup refuses `GAWE_CONTRACT_DOCUMENTS=upload` with it, and refuses to start at all unless the org's `document_bound` probe passed (D8). There is no fallback to uploads |
| B. Source everywhere, uploads removed | The cleanest rule, but it changes the demo, every contract benchmark and the scripted model's scenes, and the expected numbers in section 5 would all move |
| C. Uploads stay, checked against the system's file | GAWE hashes the upload and compares it with the contract's file. It needs the same fetch as A, plus a second copy of the text that can disagree. Nothing gained over A |

### D2. A run started from a contract acts only on that contract

With a source, the run's `source_id` names the contract. Every contract-bound action in that run
(reading it, the rating, its restore and the signature) must name the same contract. Email
takes no contract id and is unchanged. The engine checks it for every step, reads included,
before preparation, policy and the tool: the app declares which argument of each tool names the
source record, and a step whose value isn't the run's `source_id` fails with `wrong_contract`
before anything is fetched. The model can't widen it, because the value is compared with the
run's, which the server set from the start request. (Rev 3 put this in preparation; rev 4 moved
it earlier so reads are covered too. The plan's S3 has the details and tests.)

Without this, a run could read C-1001's file and rate C-1002. That's the upload gap again, moved
into the plan.

### D3. Binding the rating to the file it was based on

The run records which file it read: the system's document id, its version id and the SHA-256 of
the bytes fetched. The record holds no text. A write must be refused if the file changed after the
read. There are two gaps to close: between the read and preparation, and between preparation and
the write.

| Option | Assessment |
|---|---|
| **A. Check at preparation, and make a file change move the contract's revision (recommended)** | The system moves the contract's revision when its file is added, replaced, unlinked or deleted, in the same transaction as the change (D8 in Salesforce; in the mock, the file and the revision share one transaction). Preparation then works in a fixed order, below. A file change at any point after the first revision read leaves the step bound to a revision that no longer holds, so the write is refused. No change to the write endpoint |
| B. The revision only | Covers preparation to write, but not read to preparation. A rating based on the old file could be prepared against the new revision and pass |
| C. Hash the file inside the Apex write | Apex would re-read and hash the file in the write's transaction. That's exact, but it uses heap and CPU per write, and it puts file handling in the customer's org |

The order in preparation, for every contract-bound step in a run with a source:
1. read the contract's revision; this is the revision the step will be bound to;
2. choose the contract's document again, from scratch, by D4's rule, and read its current
   version. If the choice fails (`document_not_found`, `document_ambiguous`,
   `document_not_linked`), the step fails with that code. If it picks a different document, or
   another version of the same one, than the run read, the step fails with `document_changed`.

Checking only that the run's old file is still linked and unchanged isn't enough. If someone
points `Gawe_Document_Id__c` at another file B while the old file A stays linked, A still checks
out, though the contract's document is now B. If the run picked its file because it was the only
one, and a second file is linked before preparation, the choice is now ambiguous. Both have to
refuse, and rerunning the choice is what makes them refuse.

Reading the revision first is what makes this safe: any change to the field or the files after
step 1 moves the revision, so the step is bound to a revision that no longer holds and the write
is refused. That rests on one invariant: every change to the contract's document selection moves
its revision. Rev 2 added a second revision read after step 2 and said it would catch a system
where a file change doesn't move the revision. It wouldn't: if nothing moves the revision, both
reads match and the write passes. A second read only refuses earlier when the revision does move,
and the write refuses then anyway, so rev 3 drops it. The invariant is proved by the
`document_bound` probe in Salesforce (D8) and by the mock's tests, not by preparation.

Deterministic tests, with a hook like the mock's existing `before_guarded_write`:
- **the ordering test:** the hook fires between preparation's two reads, whichever comes first
  in the code, and gives the file a new version. With the revision read first, the choice in
  step 2 sees the new version and refuses. With the order swapped, the old file checks out, the
  revision read then returns the new revision, and the write would pass. This is the one
  interleaving that tells the two orders apart; a change before both reads or after both is
  refused either way;
- the file gets a new version between the run's read and preparation, and after preparation but
  before the write (refused in either order; kept as plain regression tests);
- `Gawe_Document_Id__c` (the mock's equivalent) moves to another linked file while the old one
  stays linked, before preparation;
- a second file is linked before preparation in a run whose file was the only one;
- the named file's link is removed before preparation.

Each must end with nothing written. Swapping steps 1 and 2 must fail the ordering test.

The document reference is stored on the run: migration 0016 adds a nullable `document_ref` (JSON:
system, document id, version id, sha256, byte size, file type). It appears in the run's audit
event and in the run view, so a reviewer can see which file version a rating was based on.

### D4. Which file is the contract's document

A Contract can have several files linked: a signed copy, drafts, an email someone dropped there.

| Option | Assessment |
|---|---|
| **A. A field names it; otherwise the only file; otherwise refuse (recommended)** | A new Contract field, `Gawe_Document_Id__c`, holds the Salesforce file (ContentDocument) id. Whoever manages the contract, or their contract tool, sets it. The file it names must be among the contract's current links, checked at fetch and again in preparation; otherwise `document_not_linked`. Without that check the field could name another contract's file, which gets around D2, and no trigger would move this contract's revision when that file changes (D3). If the field is empty and exactly one file is linked, GAWE reads that one. With none, it refuses `document_not_found`; with several and no field, `document_ambiguous`. GAWE always reads the file's latest version. Setting the field updates the Contract, so it moves the revision. A file linked to two contracts is allowed: a change to it moves both revisions |
| B. The newest linked file | No setup. But anyone who can attach a file (a sales rep, an email integration, a portal) changes what GAWE reads, silently |
| C. A naming rule (e.g. "*-signed.pdf") | Fragile and different in every company |

**Salesforce requires the field (decided by the owner on 2026-12-06).** Salesforce returns only
the links GAWE's user can see. A contract with a second file hidden by sharing looks like it has
one, so "the only linked file" can't be trusted there. In Salesforce mode an empty
`Gawe_Document_Id__c` is refused: `document_not_named` when files are linked,
`document_not_found` when none are. A named file GAWE can't see is `document_not_linked`. The
mock keeps the "only file" fallback, since it shows GAWE every link.

### D5. Turning files into text

Today GAWE refuses to parse files. Real contracts are PDF or Word, so it has to start. Parsing
hostile files is risky in its own right: malformed PDFs, zip bombs in `.docx`, XML entity tricks,
and text a person can't see but the Reader will.

| Option | Assessment |
|---|---|
| **A. Parse in GAWE, in a separate process with hard limits (recommended)** | Accepted types: PDF with a text layer, `.docx`, plain text and Markdown. The type comes from the file's leading bytes; the extension and the system's label must agree with them. Extraction runs in a child process, isolated and limited as set out below. Over a limit, the run is refused with a reason, never cut short: a cut-off document could lose the liability clause. Encrypted PDFs (`document_encrypted`), PDFs with no text layer (`document_has_no_text`) and files with large images or too little text for their pages (D6) are refused. PDF uses `pypdf`, a new runtime dependency (pure Python). `.docx` uses the standard library's `zipfile` and an XML parser with entities and external references turned off (`defusedxml`, a second new dependency) |
| B. Text formats only | Nothing new to parse, but real contracts are almost never plain text. The milestone would prove the plumbing and miss the point |
| C. An external extraction or OCR service | It handles scans too, but every contract goes to another company. That's a decision for a customer, not a default |

**Limits on the file and its text:**
- the file at most 10 MB. In Salesforce, the size the version record reports is checked before the
  download, and the download is counted while it streams and stopped at the limit, whatever the
  reported size said;
- a `.docx` unpacked at most 50 MB and 2,000 parts, checked from the zip's directory before
  anything is unpacked, and again while unpacking;
- a PDF at most 500 pages;
- the text at most 200,000 characters, the same cap as uploads.

**What the child process gets, and what it can't do:**
- the file's bytes on standard input, and nothing else: an empty environment (so no Salesforce,
  database or signing credentials), no inherited open files, and an empty temporary folder as its
  working folder, removed afterwards;
- a wall-clock limit of 30 seconds, after which the parent kills it; the run is refused with
  `document_timeout`;
- on Linux, hard limits on memory (512 MB of address space) and CPU time (30 s), set in the child
  before it reads anything. A child that hits either dies, and the run is refused with
  `document_unreadable`;
- at most two extractions at a time in one GAWE process. A third start is refused at once with
  `extraction_busy` (HTTP 429), not queued, so a burst of hostile files can't pile up memory.

**What isn't enforced, and is said so:**
- **The child isn't a security boundary.** It runs as the same operating-system user as GAWE,
  with the same file permissions and network access. An empty environment and an empty working
  folder keep secrets out of what it's handed; they don't stop it opening `.env`, the SQLite
  stores or anything else that user can read, by path, and sending it out. Only a parser bug that
  runs code would make it do that, but nothing here prevents it if one does. What the child does
  provide is resource isolation: a hostile file can't take the service's memory, CPU or time.
- **Making it a boundary** needs the child under its own user with no read access to GAWE's files,
  or a container or sandbox (Linux namespaces with no network, seccomp, or a separate extraction
  service). That's a deployment choice, not built in M37. The deployment docs say so, and a threat
  row records it.
- **Memory and CPU limits are Linux only.** On macOS only the wall-clock kill and the concurrency
  cap hold. macOS is for development: startup logs a warning there when the source is on. Any
  other platform without the limits refuses to start with the source on.

Extraction happens while the run is being started, so a hostile file can hold that request for up
to 30 seconds. With the two-at-a-time cap, that's accepted and documented.

### D6. What counts as the document's text

Extraction decides what the Reader sees, and a person may see something else when they open the
file.

- **Text a person can't see** (white or tiny text in a PDF, hidden runs in Word) is kept. The
  Reader treats it as data and flags text aimed at reviewers, as it does with C-1003's HTML
  comment. The run records how many characters were hidden, where the format makes that knowable
  (Word, yes; PDF, only roughly). A hidden-text count above zero is shown on the run, so an
  approver knows the file says more than it shows.
- **Word tracked changes:** the text reads as if they were accepted (insertions in, deletions
  out). A file with unresolved tracked changes is also marked on the run, since it isn't final.
- **Word comments, headers and footers:** comments are left out (not part of the contract);
  headers and footers are kept.
- **PDF annotations and form fields:** left out.
- **Image content is refused by area, whatever text sits beside it.** A file whose text layer
  covers only part of it would pass the "no text" check while missing the actual terms, which is
  the same loss the no-truncation rule prevents. Rev 2's rule (an image and fewer than 200
  characters of text) let a scanned page through if it also carried a header line or hidden text,
  so text on the page no longer counts for anything. The rule:
  - **PDF:** on any page, add up the area of every image drawn on it, as placed on the page
    (pypdf gives each image's placement through its content stream). Over a quarter of the page
    refuses the file with `document_has_images`. Many small images tiling a page add up the same
    way;
  - **Word:** a `.docx` has no pages until something lays it out, so the sum can't be per page.
    Instead, images in the body (not headers or footers) are grouped: images in the same
    paragraph, or in consecutive paragraphs with no text between them, form one group. Each
    group's area, as the images are drawn, is compared with a quarter of the page size in that
    section's settings. Images separated by text are separate groups, so a long contract with
    several small figures passes; a page tiled from small images with nothing between them is
    one group and is refused. Nothing is summed across the whole document.

  Logos and small figures pass. A scanned signature page, a page that is mostly a diagram, or a
  photo of a site are refused, which is the safe direction. The threshold is a constant with
  tests, to be tuned on real files.

  This is a rule about images, not a detector of scans, and the design doesn't claim more. It
  misses text that isn't stored as text or as an image: words converted to vector outlines, or
  drawn with fonts that have no text mapping. For those, the extracted text is short against the
  file's page count: a PDF that averages under 500 characters a page is refused with
  `document_text_too_sparse`. That's also a guess, and it's listed as one in section 6.

The marks are counts and flags, never text, so they can't carry the document's words anywhere
(T11).

### D7. The mock and offline tests

- `MockCLM` keeps a document per contract, with versions, in the same SQLite database. The four
  sample files become C-1001 to C-1003's documents; C-1004 gets one too. A test hook replaces a
  file, which moves the contract's revision, as Salesforce will.
- PDF and `.docx` test files are generated by the tests, not stored as binaries in the repo.
- Hostile test files: a zip bomb, a `.docx` with an XML entity bomb and an external entity, a PDF
  with thousands of pages, an encrypted PDF, an image-only PDF, a PDF whose leading bytes say
  something its extension doesn't, white-text and hidden-run injections, unresolved tracked
  changes, and a file one character over the text limit. Each must be refused or marked as D5
  and D6 say, inside the time limit.
- Word image grouping: a 20-page contract with six small figures, each between paragraphs of
  text, accepted; the same figures placed back to back with no text between them, refused.
- Image content: a text cover page followed by image pages; a full-page scan that also carries
  200 or more selectable characters (a header line, and separately hidden text); a page tiled
  from many small images; a text contract with a scanned signature page; and a Word file with a
  pasted full-page scan; each refused. A PDF whose terms are vector outlines, refused as too
  sparse. A text contract with a small logo in PDF and in Word, each accepted.
- Isolation: the child's environment is empty (this checks what it's handed, not what it can
  open); a download larger than its reported size stops at
  the limit; a third concurrent extraction is refused with `extraction_busy`; a child that sleeps
  past the wall clock is killed. On Linux, a child that allocates past the memory limit dies and
  the run is refused. Linux-only tests are skipped elsewhere, with the reason.
- The fake Salesforce gains the file endpoints: the links query, the version query and the
  download.

### D8. Salesforce

- **Reading.** GAWE queries the contract's file links (`ContentDocumentLink` by the contract's
  record id), picks the file as D4 says, reads its latest `ContentVersion` (id, size, type,
  checksum) and downloads the bytes from the REST `VersionData` endpoint. Not through Apex: Apex
  heap limits would cap the file size.
- **Moving the revision.** New triggers bump `Gawe_Revision__c` on every linked Contract when:
  - a new file version is uploaded (`ContentVersion`, after insert);
  - a file is linked or unlinked (`ContentDocumentLink`, after insert and after delete);
  - a file is deleted (`ContentDocument`, before delete).

  Each bump goes through the existing Contract trigger, so it stays "old plus one".
- **Access.** GAWE's credential stays read-only. The permission set gains read on the new field
  only. Whether an integration-license user can query and download files linked to contracts it
  can read is the first thing the plan checks live, before any other step depends on it. If it
  can't, the fallback is a read-only Apex endpoint that returns the file reference, with the
  download still over REST.
- **Proof.** `connector-probes salesforce` gains a probe, `document_bound`: upload a new version
  of C-1004's file between GAWE's read and the write, and check that the write is refused. Run it
  also with a link removed, with a link added, with `Gawe_Document_Id__c` moved to another file
  linked to the same contract, and with it pointed at a file linked only to another contract.
  Each change must move the revision; that's the invariant D3 relies on. The result goes into `proved.json` with the write guarantees.
  The proof is bound to the org it ran against: `proved.json` records the org (a hash of its
  15-character id, never the host) and the probe revision, and a proof from another org or an
  older probe proves nothing. Startup reads the org id from GAWE's org endpoint before trusting
  the proof.
  If `document_bound` didn't pass, startup in Salesforce mode refuses, with a message naming the
  probe. There's no prepare-only fallback here: a rating with no checked document has nothing
  safe to prepare, and uploads would bring back the gap M37 closes.
- **Seeding.** The seed script attaches each sample as a text file to C-1001 to C-1004. The live
  tests attach a generated PDF and `.docx` to C-1004 and restore it afterwards.

### D9. API and UI

- `POST /v1/runs` for contract review takes `source_id` when the source is on, as IT access does
  today. An upload is refused with the existing message.
- The start form shows a contract id field instead of the file picker when the profile has a
  source. IT access's ticket field already works this way.
- The run view shows the document reference and the D6 marks (counts and flags, not text).
- Refusal codes reach the caller as fixed words, never the file's text or name: `document_not_found`,
  `document_ambiguous`, `document_not_linked`, `document_too_large`, `document_too_long`,
  `document_type_mismatch`, `document_encrypted`, `document_has_no_text`,
  `document_has_images`, `document_text_too_sparse`, `document_timeout`, `document_unreadable`,
  `extraction_busy`.

### D10. Measuring coverage (rev 4)

Contracts without an unambiguous document, or whose content can't be extracted well enough under
the supported rules, get no automated rating. They need a file chosen, a better file, or a
person's review. How much real-world coverage that costs has to be measured, not guessed. A
refused start today leaves nothing behind: `start_run` returns HTTP 400 before any run exists.
So:

- **Every document attempt is recorded, accepted or refused.** A row per attempt: tenant,
  contract id, outcome (`accepted` or `refused`), the code when refused, the run id when
  accepted, who started it, and when. No file content or file name. The accepted rows are the
  denominator, so refusal rates are rates, not counts.
- **Only eligible attempts are recorded.** The caller is signed in and allowed to start the
  profile, the request is well formed, and the outcome is about the document: accepted, or
  refused with a document code (D9's list without `extraction_busy`, plus `document_not_found`,
  `document_ambiguous`, `document_not_linked`). Busy refusals, authentication failures,
  malformed requests and connector outages (the system unreachable or failing) are left out of
  coverage. They go to operational telemetry only.
- **"Accepted" isn't "rated".** An accepted document starts a run; the run may still be refused
  by policy, rejected by a person, or fail. A rating counts only as a confirmed write: the step
  executed and its read-back confirmed what the system recorded. Preparation, an approval, or a
  run that ended without that write don't count.
- **A report over an inventory.** `python -m gawe.admin coverage` lists every contract the
  integration can see, from the contract system itself (the mock's contracts; in Salesforce,
  the Contracts with a GAWE id that GAWE's credential can query), and joins its attempts and
  confirmed ratings. Each contract shows two separate facts: its latest attempt (when, outcome,
  code) and its latest confirmed rating (when, level). A contract can have an older rating and a
  newer refusal; both show. A contract is **unresolved** when its latest attempt was refused
  and no confirmed rating is newer than that attempt; **never tried** when it has no attempt.
  Totals: attempts, accepted, refused by code, and the refusal rate, for a tenant and a period,
  all with the same exclusions. The report covers eligible contracts visible to GAWE, and says
  so; contracts GAWE's credential can't see aren't in it.
- **Telemetry:** a counter of attempts with bounded labels only (outcome and code). Contract
  ids and people's ids stay in the database, never in metric labels.
- **Storage:** a `document_attempts` table in migration 0016, next to `runs.document_ref`,
  while that migration is still unshipped. Tenant-scoped like runs.

The separate record keeps the API's behaviour: a refused start is still a 400 and creates no
run. Failing a run at start instead was considered and not chosen: it would change what
starting a run means, and IT access's refusals would then differ from contract review's.

## 4. What changes, if approved

- **Shared (any app):**
  - `gawe.core.documents`: type detection, the extraction child process with its isolation, the
    limits, the concurrency cap, the image and sparse-text rules and the D6 marks;
  - `DocumentSource.fetch` returns the text with a document reference; IT access returns its
    ticket id and revision as the reference;
  - the preparation check in D3's order: the revision, then the document chosen again and
    compared with the run's (`document_changed`);
  - the run's `document_ref` and the `document_attempts` record (migration 0016);
  - the coverage report and the attempts counter (D10).
- **Contract review:** a source when `GAWE_CONTRACT_DOCUMENTS=source` or in Salesforce mode; the
  same-contract check (D2); the checked document reference in preparation.
- **Mock:** documents and versions in `MockCLM`.
- **Salesforce:** the file reading, the new field, the three triggers with Apex tests, the
  permission set line, the probe, and the seed's attachments.
- **API and UI:** D9.
- **Dependencies:** `pypdf` and `defusedxml`, both pinned, both runtime.
- **Tests:** extraction, its hostile and image-bearing files and its resource limits (D7); the
  same-contract refusal; D3's timing and selection tests (a new version at each point, the field
  moved to another linked file, a second file making the choice ambiguous, a link removed); a
  named file that isn't linked (D4); the mock and fake Salesforce sources; live
  tests and the probe gated by `GAWE_SF_*`; startup refusing `upload` in Salesforce mode, and
  refusing Salesforce mode when `document_bound` isn't proved; the API refusing an upload once
  the source is on; a negative matrix (each check removed in turn must fail a test, including
  swapping D3's two steps, comparing only the old file instead of choosing again, and the link
  check).
- **Docs:**
  - threat model: T31's limit closes; new rows for hostile files, hidden text, the wrong file and
    the wrong contract; the "Not covered yet" line on parsing changes;
  - `docs/salesforce.md`: the new field, the triggers, attaching a file;
  - the API docs for `source_id` in contract review and the run's document reference;
  - the roadmap row and both completion records.

## 5. Expected changes to existing numbers

None with the defaults: the mock keeps uploads, so every benchmark group and the demo should be
identical. Migration 0016 adds a schema check or two. The test counts grow.

## 6. Limits

- One file per contract. Amendments and schedules in other files aren't read.
- No OCR: a scanned contract is refused, not read.
- Extraction can differ from what a person sees, especially in PDFs (columns, tables, reading
  order). D6 marks what it can, not everything.
- A PDF's hidden-text count is approximate; Word's is exact.
- Proved on a Developer Edition org with seeded files and no other users. Real orgs may have file
  automations, Files Connect, or other tools linking files to contracts.
- Contracts without an unambiguous document, or whose content can't be adequately extracted
  under the supported rules, receive no automated rating. These cases need a file chosen, a
  suitable replacement file, or manual review. Refusal rates and unresolved cases (D10) show how
  much real-world coverage this costs. `Gawe_Document_Id__c` has to be set by something; without
  it, a contract with several files is refused.
- The coverage report covers contracts GAWE's credential can see, nothing else. It can't see
  files attached where GAWE's user has no access, so it can't prove a contract's file set is
  complete; requiring the named field (D4) is what stops a hidden file from changing the choice.
- In Salesforce, GAWE reads only files its user can see. A named file hidden from it is refused,
  not read; an unnamed contract is refused whatever GAWE can see.
- New parsing code is attack surface even in a child process. The limits keep a hostile file from
  taking the service down; they don't prove the parser has no bugs.
- The extraction child isn't a security boundary: it runs as GAWE's user, can read what GAWE can
  and can reach the network. Its memory and CPU limits hold only on Linux (D5).
- The image-area and sparse-text rules are thresholds, not scan detection. They over-refuse honest
  files with large images, and a file built to sit just under both could still hide terms from
  extraction.
- Write safety rests on every change to a contract's document selection moving its revision.
  Preparation can't check that; the probe and the mock's tests do.
- Starting a run can take up to 30 seconds while a file is extracted.
- Found in the build (S6): the live file cases used generated files (python-docx, and an image
  embedded in a PDF). No file saved by Word, from a scanner or with an OCR text layer has been
  through extraction, so the image and sparse-text thresholds are untuned on real files.
- Found in the build (S6): `make demo` inherits `.env`'s OIDC settings, which the memory demo
  can't use. Fixed after M37 (2026-12-06): the demo forces token sign-in and leaves out
  `GAWE_OIDC_*`.

## 7. Questions for the owner

1. D1 to D9 as recommended?
2. Two new runtime dependencies, `pypdf` and `defusedxml`. Acceptable, or text formats only for
   now (D5 option B)?
3. The live steps need you to deploy the new triggers and field, and to run the seed. Same split
   as M31: you run everything that uses the admin login.
4. Name: M37, leaving M33 (governed roles) unstarted?
