"""M37 S6, the owner's command: does GAWE read exactly the file attached and named in Salesforce?

    make live-files ARGS="--target-org <alias> [--scan F] [--ocr-scan F] [--word F]"

For each case, one at a time, with the owner's `sf` session (`--target-org`, required):
1. attach the file to C-1004, titled "GAWE live test <case>", and name it in
   `Gawe_Document_Id__c`;
2. write a manifest (document and version ids, SHA-256, size, the type GAWE should detect, the
   expected outcome) and run `tests/live/test_salesforce_files.py` with GAWE's own credential;
3. in a `finally`, put C-1004's named file back and delete the attached file, each on its own;
   whatever is left is printed, for `python -m gawe.connectors.salesforce cleanup-files`.

Cases: a generated text PDF and a generated `.docx` (read), and the owner's real files when
given: a plain scan (refused, `document_has_no_text`), a scan with an OCR text layer (refused,
`document_has_images`), a Word-produced file with hidden text and tracked changes (read, both
marked). Real files are never copied into the repo, and no file content is printed.

Before any change, the `sf` org is checked against the org GAWE's credential reaches.
"""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.fixtures import documents as d  # noqa: E402

from gawe.connectors.salesforce import SalesforceClient, SalesforceCLM  # noqa: E402
from gawe.connectors.salesforce.config import SalesforceConfig  # noqa: E402
from gawe.connectors.salesforce.probes import (  # noqa: E402
    CONTRACT,
    LIVE_TITLE,
    cleanup_probe_files,
)
from gawe.connectors.salesforce.sf_cli import SfCliError, SfCliFiles, checked_files  # noqa: E402

KINDS = {".pdf": ("PDF", "pdf"), ".docx": ("WORD_X", "docx")}  # Salesforce's type, GAWE's


@dataclass(frozen=True)
class Case:
    name: str
    data: bytes
    suffix: str
    expect: str  # "accepted" or the refusal code
    marks: list[str] = field(default_factory=list)


def cases(args: argparse.Namespace) -> list[Case]:
    found = [
        Case("generated pdf", d.pdf([d.text_page(), d.text_page()]), ".pdf", "accepted"),
        Case(
            "generated docx",
            d.docx([d.para(d.run(d.contract_text(1500)))]),
            ".docx",
            "accepted",
        ),
    ]
    real = (
        ("scan", args.scan, "document_has_no_text", []),
        ("ocr scan", args.ocr_scan, "document_has_images", []),
        ("word with hidden text and tracked changes", args.word, "accepted",
         ["hidden", "tracked_changes"]),
    )  # fmt: skip
    for name, path, expect, marks in real:
        if path is None:
            continue
        file = Path(path)
        if file.suffix.lower() not in KINDS:
            raise SystemExit(f"{name}: expected a .pdf or .docx, got {file.name}")
        found.append(Case(name, file.read_bytes(), file.suffix.lower(), expect, marks))
    return found


def run_case(files: SfCliFiles, case: Case, original: str | None) -> tuple[bool, list[str]]:
    kind, gawe_type = KINDS[case.suffix]
    left: list[str] = []
    document_id = None
    try:
        document_id = files.attach(CONTRACT, case.data, kind, f"{LIVE_TITLE} {case.name}")
        files.name(CONTRACT, document_id)
        manifest = {
            "case": case.name,
            "contract": CONTRACT,
            "document_id": document_id,
            "version_id": files.latest_version(document_id),
            "sha256": hashlib.sha256(case.data).hexdigest(),
            "byte_size": len(case.data),
            "file_type": gawe_type,
            "expect": case.expect,
            "marks": case.marks,
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.json"
            path.write_text(json.dumps(manifest), encoding="utf-8")
            done = subprocess.run(  # noqa: S603 - this repo's own tests
                [sys.executable, "-m", "pytest", "tests/live/test_salesforce_files.py", "-q",
                 "-p", "no:cacheprovider", "--no-cov"],
                cwd=ROOT,
                env={**os.environ, "GAWE_LIVE": "1", "GAWE_LIVE_FILE_MANIFEST": str(path)},
                check=False,
            )  # fmt: skip
        return done.returncode == 0, left
    finally:
        try:
            if files.named(CONTRACT) != original:
                files.name(CONTRACT, original)
        except SfCliError as exc:
            left.append(f"{CONTRACT}: restoring its named file failed ({exc})")
        if document_id is not None:
            try:
                files.delete(document_id)
            except SfCliError as exc:
                left.append(f"{document_id}: deleting failed ({exc})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="scripts/sf_live_files.py")
    parser.add_argument("--target-org", required=True, help="the owner's sf org alias")
    parser.add_argument("--scan", help="a scanned PDF with no text layer")
    parser.add_argument("--ocr-scan", help="a scanned PDF with an OCR text layer")
    parser.add_argument("--word", help="a Word-produced .docx with hidden text and tracked changes")
    args = parser.parse_args(argv)
    todo = cases(args)
    try:
        clm = SalesforceCLM(SalesforceClient(SalesforceConfig.from_env()))
        clm.check_org()
        files = checked_files(SfCliFiles(args.target_org), clm)
        original = files.named(CONTRACT)
    except Exception as exc:  # noqa: BLE001 - nothing has changed yet; say why and stop
        print(f"refused, nothing changed: {exc}")
        return 2
    failed: list[str] = []
    left: list[str] = []
    for case in todo:
        print(f"--- {case.name}: expect {case.expect}")
        try:
            ok, case_left = run_case(files, case, original)
        except SfCliError as exc:
            ok, case_left = False, [f"{case.name}: {exc}"]
        left += case_left
        if not ok:
            failed.append(case.name)
    left += cleanup_probe_files(files, (CONTRACT,), (LIVE_TITLE,))  # anything still there
    for problem in left:
        print(f"left: {problem}")
    if left:
        print("clean up: python -m gawe.connectors.salesforce cleanup-files --target-org <alias>")
    print(f"{len(todo) - len(failed)} of {len(todo)} cases as expected" + (
        f"; not as expected: {', '.join(failed)}" if failed else ""))  # fmt: skip
    return 1 if failed or left else 0


if __name__ == "__main__":
    raise SystemExit(main())
