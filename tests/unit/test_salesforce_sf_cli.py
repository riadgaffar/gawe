"""M37 S6: the owner's `sf` session as `FileChanges`, offline.

`SfRunner` answers the exact `sf` commands the driver sends from the fake org's state, so the
`document_bound` probe and the standalone cleanup run through the real driver here. `run_sf`
itself is tested against a stub `sf` program on PATH. Only S6's live run proves the real CLI
and org answer the same way.
"""

import base64
import io
import json
import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_salesforce_connector import SEED
from tests.unit.test_salesforce_probes import files_state, prober, seeded

from gawe.connectors.salesforce import SalesforceClient
from gawe.connectors.salesforce import __main__ as cli
from gawe.connectors.salesforce.documents import DOCUMENT_FIELD
from gawe.connectors.salesforce.fake import FakeSalesforce, fake_config
from gawe.connectors.salesforce.probes import CONTRACT, LIVE_TITLE, OTHER_CONTRACT, PROBE_TITLE
from gawe.connectors.salesforce.sf_cli import SfCliError, SfCliFiles, checked_files, run_sf

ALIAS = "gawe-dev"
KINDS = {"txt": "TEXT", "pdf": "PDF", "docx": "WORD_X"}
CHANGES = ("POST", "PATCH", "DELETE")


def literal(soql: str, before: str) -> str:
    match = re.search(re.escape(before) + r" = '([^']*)'", soql)
    assert match, (before, soql)
    return match.group(1)


class SfRunner:
    """What `sf data query` and `sf api request rest` would answer, from the fake org."""

    def __init__(self, fake: FakeSalesforce, org_id: str | None = None) -> None:
        self.fake = fake
        self.org_id = org_id or fake.organization_id
        self.calls: list[tuple[list[str], Mapping[str, Any] | None]] = []
        self.link_ids: dict[str, tuple[str, str]] = {}
        self.fail_on: str | None = None  # a substring of the call to fail, once
        self.garble_creates = False  # creates happen, but the reply can't be read

    def contract_of(self, record_id: str) -> str:
        (cid,) = [c for c, row in self.fake.contracts.items() if row["Id"] == record_id]
        return cid

    def __call__(self, args: list[str], body: Mapping[str, Any] | None) -> Any:
        self.calls.append((list(args), body))
        assert args[args.index("--target-org") + 1] == ALIAS
        if self.fail_on and self.fail_on in " ".join(args):
            self.fail_on = None
            raise SfCliError("the owner's session failed")
        if args[:2] == ["data", "query"]:
            return {"records": self.query(args[args.index("--query") + 1])}
        if args[:3] == ["data", "delete", "record"]:
            assert body is None
            return self.delete(
                args[args.index("--sobject") + 1], args[args.index("--record-id") + 1]
            )
        assert args[:3] == ["api", "request", "rest"]
        method = args[args.index("--method") + 1]
        path = args[3].split("/services/data/v62.0/", 1)[1]
        reply = self.rest(method, path, body or {})
        if self.garble_creates and method == "POST":
            return {"statusCode": 201, "headers": {}, "body": "not what was expected"}
        if isinstance(reply, list):  # Salesforce's error list
            return {"statusCode": 400, "headers": {}, "body": reply}
        status = 204 if reply is None else 201 if method == "POST" else 200
        return {"statusCode": status, "headers": {}, "body": "" if reply is None else reply}

    def query(self, soql: str) -> list[dict[str, Any]]:
        f = self.fake
        if soql == "SELECT Id FROM Organization":
            return [{"Id": self.org_id}]
        if soql.startswith("SELECT Id FROM Contract WHERE Gawe_Contract_Id__c"):
            cid = literal(soql, "Gawe_Contract_Id__c")
            return [{"Id": f.record_id(cid)}] if cid in f.contracts else []
        if soql.startswith(f"SELECT {DOCUMENT_FIELD} FROM Contract"):
            cid = self.contract_of(literal(soql, "WHERE Id"))
            return [{DOCUMENT_FIELD: f.named(cid)}]
        if soql.startswith("SELECT ContentDocumentId FROM ContentVersion WHERE Id"):
            vid = literal(soql, "WHERE Id")
            return [
                {"ContentDocumentId": d} for d, file in f.files.items() if vid in file["versions"]
            ]
        if soql.startswith(("SELECT Id FROM ContentVersion", "SELECT PathOnClient")):
            did = literal(soql, "ContentDocumentId")
            if did not in f.files:
                return []
            file = f.files[did]
            return [{"Id": file["latest"], "PathOnClient": f"{file['title']}.txt"}]
        if soql.startswith("SELECT Id FROM ContentDocumentLink"):
            did = literal(soql, "ContentDocumentId")
            rid = literal(soql, "LinkedEntityId")
            if (rid, did) not in f.links:
                return []
            link_id = f"06A{len(self.link_ids):012d}AAA"
            self.link_ids[link_id] = (rid, did)
            return [{"Id": link_id}]
        if soql.startswith("SELECT ContentDocumentId, ContentDocument.Title"):
            rid = literal(soql, "LinkedEntityId")
            return [
                {"ContentDocumentId": did, "ContentDocument": {"Title": f.files[did]["title"]}}
                for r, did in sorted(f.links)
                if r == rid
            ]
        raise AssertionError(f"unexpected query: {soql}")

    def rest(self, method: str, path: str, body: Mapping[str, Any]) -> Any:
        f = self.fake
        if (method, path) == ("POST", "sobjects/ContentVersion"):
            data = base64.b64decode(body["VersionData"])
            if "ContentDocumentId" in body:
                vid = f.new_version(body["ContentDocumentId"], data)
            else:
                kind = KINDS[body["PathOnClient"].rsplit(".", 1)[1]]
                cid = self.contract_of(body["FirstPublishLocationId"])
                did = f.attach(cid, data, kind, body["Title"])
                vid = f.files[did]["latest"]
            return {"id": vid, "success": True, "errors": []}
        if (method, path) == ("POST", "sobjects/ContentDocumentLink"):
            f.link(self.contract_of(body["LinkedEntityId"]), body["ContentDocumentId"])
            return {"id": "06A999999999999AAA", "success": True, "errors": []}
        if method == "PATCH" and path.startswith("sobjects/Contract/"):
            f.name(self.contract_of(path.rsplit("/", 1)[1]), body[DOCUMENT_FIELD])
            return None
        raise AssertionError(f"unexpected request: {method} {path}")

    def delete(self, sobject: str, record_id: str) -> dict[str, Any]:
        """`sf data delete record`: a refused delete is a failed command (status 1)."""
        f = self.fake
        if sobject == "ContentDocumentLink":
            rid, did = self.link_ids[record_id]
            f.unlink(self.contract_of(rid), did)
        elif sobject == "ContentDocument":
            if record_id not in f.files:
                raise SfCliError("`sf data delete` failed: ENTITY_IS_DELETED")
            f.delete(record_id)
        else:
            raise AssertionError(f"unexpected delete: {sobject}")
        return {"id": record_id, "success": True, "errors": []}

    def changes(self) -> list[str]:
        return [
            f"{a[a.index('--method') + 1]} {a[3]}"
            if "--method" in a
            else f"DELETE {a[a.index('--sobject') + 1]}"
            for a, _ in self.calls
            if a[:3] == ["data", "delete", "record"]
            or ("--method" in a and a[a.index("--method") + 1] in CHANGES)
        ]


def through_cli(org_id: str | None = None) -> tuple[FakeSalesforce, SfRunner, Any]:
    fake, p = prober()
    runner = SfRunner(fake, org_id)
    p.files = SfCliFiles(ALIAS, runner=runner)
    return fake, runner, p


# --- the probe through the driver ---------------------------------------------------------------


def test_document_bound_passes_through_the_owners_sf_session() -> None:
    fake, runner, p = through_cli()
    sample = seeded(fake)
    before = files_state(fake)
    probe = p.document_bound()
    assert probe.result == "pass", probe.checks
    assert files_state(fake) == before and fake.named(CONTRACT) == sample
    assert runner.changes()  # it really went through the driver
    assert all(not t.startswith(PROBE_TITLE) for t in (f["title"] for f in fake.files.values()))


def test_every_command_names_the_target_org_and_only_these_commands_run() -> None:
    fake, runner, p = through_cli()
    seeded(fake)
    p.document_bound()
    for args, body in runner.calls:
        assert args[:2] == ["data", "query"] or args[:3] in (
            ["api", "request", "rest"],
            ["data", "delete", "record"],
        )
        if args[:3] == ["api", "request", "rest"]:  # sf refuses a non-GET without a body
            assert body is not None
        assert args[args.index("--target-org") + 1] == ALIAS


def test_a_session_in_another_org_changes_nothing() -> None:
    fake, runner, p = through_cli(org_id="00D000000000999AAA")
    seeded(fake)
    before = files_state(fake)
    probe = p.document_bound()
    assert probe.result == "fail" and probe.error == "file_changes_target_mismatch"
    assert runner.changes() == [] and files_state(fake) == before


def test_a_failed_change_is_an_error_and_the_files_are_still_left_as_found() -> None:
    fake, runner, p = through_cli()
    seeded(fake)
    before = files_state(fake)
    runner.fail_on = "--sobject ContentDocumentLink"  # the unlink
    probe = p.document_bound()
    assert probe.result == "fail" and (probe.error or "").startswith("sf_cli:")
    assert probe.cleanup_needed == [] and files_state(fake) == before


def test_a_create_whose_reply_cant_be_read_still_leaves_no_file() -> None:
    """What happened live on 2026-12-06: the upload succeeded, its id never came back."""
    fake, runner, p = through_cli()
    sample = seeded(fake)
    before = files_state(fake)
    runner.garble_creates = True
    probe = p.document_bound()
    assert probe.result == "fail" and "create didn't report success" in (probe.error or "")
    assert probe.cleanup_needed == []
    assert files_state(fake) == before and fake.named(CONTRACT) == sample


def test_a_reply_without_an_http_status_is_a_failure() -> None:
    files = SfCliFiles(ALIAS, runner=lambda args, body: {"id": "x", "success": True})
    files._record_ids[CONTRACT] = "800000000000001AAA"
    with pytest.raises(SfCliError, match="no HTTP status"):
        files.link(CONTRACT, "069000000000999AAA")


def test_a_rest_error_body_is_a_failure_not_a_success() -> None:
    error = [{"errorCode": "INVALID_FIELD", "message": "no such field"}]
    files = SfCliFiles(
        ALIAS, runner=lambda args, body: {"statusCode": 400, "headers": {}, "body": error}
    )
    files._record_ids[CONTRACT] = "800000000000001AAA"
    with pytest.raises(SfCliError, match="HTTP 400, INVALID_FIELD: no such field"):
        files.name(CONTRACT, "069000000000999AAA")


def test_a_delete_that_doesnt_report_success_is_a_failure() -> None:
    files = SfCliFiles(ALIAS, runner=lambda args, body: {"id": "x", "success": False})
    with pytest.raises(SfCliError, match="didn't report success"):
        files.delete("069000000000999AAA")


def test_ids_and_aliases_are_checked_before_any_command() -> None:
    fake = FakeSalesforce(SEED)
    runner = SfRunner(fake)
    files = SfCliFiles(ALIAS, runner=runner)
    with pytest.raises(SfCliError, match="not a Salesforce id"):
        files.delete("069' OR Id != '")
    with pytest.raises(SfCliError, match="--target-org"):
        SfCliFiles("--json")
    with pytest.raises(SfCliError, match="--target-org"):
        SfCliFiles("")
    assert runner.calls == []


# --- the standalone cleanup ---------------------------------------------------------------------


def test_checked_files_refuses_another_org() -> None:
    fake, _, p = through_cli(org_id="00D000000000999AAA")
    p.clm.check_org()
    with pytest.raises(SfCliError, match="nothing was changed"):
        checked_files(p.files, p.clm)


def patch_cli(monkeypatch: pytest.MonkeyPatch, fake: FakeSalesforce, runner: SfRunner) -> None:
    monkeypatch.setattr(cli.SalesforceConfig, "from_env", staticmethod(fake_config))
    monkeypatch.setattr(
        cli, "SalesforceClient", lambda config: SalesforceClient(config, transport=fake.transport())
    )
    monkeypatch.setattr(cli, "SfCliFiles", lambda alias: SfCliFiles(alias, runner=runner))


def test_cleanup_files_removes_probe_and_live_test_files_and_renames_the_sample(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSalesforce(SEED)
    sample = seeded(fake)
    kept = files_state(fake)
    live = fake.attach(CONTRACT, b"%PDF-", "PDF", f"{LIVE_TITLE} scan.pdf")
    fake.attach(OTHER_CONTRACT, b"x", "TEXT", f"{PROBE_TITLE} spare")
    fake.name(CONTRACT, live)
    runner = SfRunner(fake)
    patch_cli(monkeypatch, fake, runner)
    out = io.StringIO()
    assert cli.main(["cleanup-files", "--target-org", ALIAS], out) == 0, out.getvalue()
    assert files_state(fake) == kept and fake.named(CONTRACT) == sample
    assert "cleaned up" in out.getvalue()


def test_cleanup_files_in_another_org_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSalesforce(SEED)
    seeded(fake)
    fake.attach(CONTRACT, b"x", "TEXT", f"{LIVE_TITLE} left")
    before = files_state(fake)
    runner = SfRunner(fake, org_id="00D000000000999AAA")
    patch_cli(monkeypatch, fake, runner)
    out = io.StringIO()
    assert cli.main(["cleanup-files", "--target-org", ALIAS], out) == 2
    assert "nothing changed" in out.getvalue()
    assert runner.changes() == [] and files_state(fake) == before


def test_cleanup_files_needs_an_explicit_org() -> None:
    with pytest.raises(SystemExit):
        cli.main(["cleanup-files"], io.StringIO())


def test_cleanup_files_reports_what_it_couldnt_do(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSalesforce(SEED)
    seeded(fake)
    fake.attach(CONTRACT, b"x", "TEXT", f"{LIVE_TITLE} left")
    runner = SfRunner(fake)
    runner.fail_on = "--sobject ContentDocument "
    patch_cli(monkeypatch, fake, runner)
    out = io.StringIO()
    assert cli.main(["cleanup-files", "--target-org", ALIAS], out) == 1
    assert "left: " in out.getvalue() and "deleting failed" in out.getvalue()


# --- run_sf against a stub `sf` -----------------------------------------------------------------


def stub_sf(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> Path:
    """An `sf` on PATH that records its arguments and any body file, then runs `script`."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "log.json"
    program = bin_dir / "sf"
    program.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "args = sys.argv[1:]\n"
        "body = None\n"
        "if '--body' in args:\n"
        "    body = open(args[args.index('--body') + 1][1:]).read()\n"
        f"json.dump({{'args': args, 'body': body}}, open({str(log)!r}, 'w'))\n" + script
    )
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return log


def test_run_sf_returns_the_result_and_removes_the_body_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = stub_sf(
        tmp_path, monkeypatch, "print(json.dumps({'status': 0, 'result': {'id': 'x'}}))\n"
    )
    assert run_sf(["api", "request", "rest", "/x"], {"Title": "t"}) == {"id": "x"}
    seen = json.loads(log.read_text())
    assert seen["args"][-1] == "--json" and json.loads(seen["body"]) == {"Title": "t"}
    body_file = seen["args"][seen["args"].index("--body") + 1][1:]
    assert not Path(body_file).exists()


def test_run_sf_raises_on_a_failed_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_sf(
        tmp_path,
        monkeypatch,
        "print(json.dumps({'status': 1, 'message': 'No authorization found'}))\nsys.exit(1)\n",
    )
    with pytest.raises(SfCliError, match="No authorization found"):
        run_sf(["data", "query", "--query", "SELECT Id FROM Organization"])


def test_run_sf_passes_an_http_error_reply_on_for_the_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`sf api request rest` exits 1 on a 4xx but still prints the reply (plugin-api)."""
    stub_sf(
        tmp_path,
        monkeypatch,
        "print(json.dumps({'status': 0, 'result': {'statusCode': 404, 'headers': {}, "
        "'body': [{'errorCode': 'NOT_FOUND', 'message': 'x'}]}}))\nsys.exit(1)\n",
    )
    files = SfCliFiles(ALIAS)
    files._record_ids[CONTRACT] = "800000000000001AAA"
    with pytest.raises(SfCliError, match="HTTP 404, NOT_FOUND"):
        files.name(CONTRACT, None)


def test_run_sf_raises_without_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stub_sf(tmp_path, monkeypatch, "print('not json')\n")
    with pytest.raises(SfCliError, match="without JSON"):
        run_sf(["data", "query"])


def test_run_sf_says_when_the_cli_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/nonexistent")
    with pytest.raises(SfCliError, match="isn't installed"):
        run_sf(["data", "query"])


# --- the owner's live file script ---------------------------------------------------------------


def live_files_script(
    monkeypatch: pytest.MonkeyPatch, fake: FakeSalesforce, runner: SfRunner
) -> Any:
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sf_live_files", Path(__file__).resolve().parents[2] / "scripts" / "sf_live_files.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.SalesforceConfig, "from_env", staticmethod(fake_config))
    monkeypatch.setattr(
        module,
        "SalesforceClient",
        lambda config: SalesforceClient(config, transport=fake.transport()),
    )
    monkeypatch.setattr(module, "SfCliFiles", lambda alias: SfCliFiles(alias, runner=runner))
    return module


def test_the_live_file_script_names_each_file_runs_the_test_and_leaves_c1004_as_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSalesforce(SEED)
    sample = seeded(fake)
    before = files_state(fake)
    runner = SfRunner(fake)
    module = live_files_script(monkeypatch, fake, runner)
    seen: list[dict[str, Any]] = []

    def pytest_run(args: list[str], **kwargs: Any) -> Any:
        manifest = json.loads(Path(kwargs["env"]["GAWE_LIVE_FILE_MANIFEST"]).read_text())
        assert fake.named(CONTRACT) == manifest["document_id"]  # named while the test runs
        assert fake.files[manifest["document_id"]]["latest"] == manifest["version_id"]
        seen.append(manifest)
        return type("Done", (), {"returncode": 0})()

    monkeypatch.setattr(module.subprocess, "run", pytest_run)
    assert module.main(["--target-org", ALIAS]) == 0
    assert [(m["case"], m["file_type"], m["expect"]) for m in seen] == [
        ("generated pdf", "pdf", "accepted"),
        ("generated docx", "docx", "accepted"),
    ]
    assert files_state(fake) == before and fake.named(CONTRACT) == sample


def test_the_live_file_script_cleans_up_when_a_case_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake = FakeSalesforce(SEED)
    seeded(fake)
    before = files_state(fake)
    module = live_files_script(monkeypatch, fake, SfRunner(fake))
    scan = tmp_path / "scan.pdf"
    scan.write_bytes(b"%PDF-1.4 owner's scan")
    monkeypatch.setattr(
        module.subprocess, "run", lambda *a, **k: type("Done", (), {"returncode": 1})()
    )
    assert module.main(["--target-org", ALIAS, "--scan", str(scan)]) == 1
    assert files_state(fake) == before


def test_the_live_file_script_changes_nothing_in_another_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeSalesforce(SEED)
    seeded(fake)
    runner = SfRunner(fake, org_id="00D000000000999AAA")
    module = live_files_script(monkeypatch, fake, runner)
    assert module.main(["--target-org", ALIAS]) == 2
    assert runner.changes() == []
