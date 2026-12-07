"""An admin's file changes through the owner's `sf` CLI session (M37 S6).

The `document_bound` probe, the standalone cleanup and the live file tests need changes GAWE's
credential can't make (by design): attaching files, new versions, links, the named field,
deletes. `SfCliFiles` makes them by running `sf`, already signed in as the owner, against the
org alias the owner names. Nothing here has a default org: the alias is required.

- Reads: `sf data query --json`.
- Deletes: `sf data delete record --json`.
- Other changes: `sf api request rest --json` against the standard REST sObject endpoints, with the
  body in a temporary file. Its `result` is `{statusCode, headers, body}`: a status outside 2xx
  is a failure, with Salesforce's error codes when the body has them. The CLI holds the
  owner's token; GAWE never reads it, and no command used here prints it.
- Before any change, callers compare `org_id()` with the org GAWE's credential reaches. The
  probe does (`file_changes_target_mismatch`); so does `checked_files`, which every other
  command uses.

`run_sf` is the one place a process starts; tests replace it with a runner that answers from
the fake org, so the probe can run through this driver offline.
"""

import base64
import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from typing import Any

from gawe.connectors.salesforce.client import soql_literal
from gawe.connectors.salesforce.config import API_VERSION
from gawe.connectors.salesforce.connector import SalesforceCLM, org_identity
from gawe.connectors.salesforce.documents import DOCUMENT_FIELD

_ID = re.compile(r"^[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?$")
_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@+-]{0,79}$")
# Salesforce's FileType for a file, from the extension GAWE gives it.
EXTENSIONS = {"TEXT": "txt", "PDF": "pdf", "WORD_X": "docx"}
TIMEOUT_SECONDS = 120

# args (without `sf` and `--json`), an optional JSON body -> the command's `result`
Runner = Callable[[list[str], Mapping[str, Any] | None], Any]


class SfCliError(Exception):
    """The `sf` command failed or answered something unexpected."""


def run_sf(args: list[str], body: Mapping[str, Any] | None = None) -> Any:
    """Runs `sf <args> --json`, the body (if any) passed as `--body @file`; returns `result`."""
    path = None
    try:
        if body is not None:
            fd, path = tempfile.mkstemp(prefix="gawe-sf-", suffix=".json")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(body, handle)
            args = [*args, "--body", f"@{path}"]
        try:
            done = subprocess.run(  # noqa: S603 - fixed program, arguments built here
                ["sf", *args, "--json"],  # noqa: S607 - the owner's own CLI on PATH
                capture_output=True,
                text=True,
                timeout=TIMEOUT_SECONDS,
                check=False,
            )
        except FileNotFoundError:
            raise SfCliError("the `sf` CLI isn't installed or isn't on PATH") from None
        except subprocess.TimeoutExpired:
            raise SfCliError(f"`sf {args[0]} {args[1]}` took over {TIMEOUT_SECONDS}s") from None
    finally:
        if path is not None:
            os.unlink(path)
    try:
        reply = json.loads(done.stdout)
    except json.JSONDecodeError:
        raise SfCliError(
            f"`sf {args[0]} {args[1]}` exited {done.returncode} without JSON output"
        ) from None
    result = reply.get("result")
    if done.returncode != 0 and reply.get("status", 0) == 0 and _is_http_reply(result):
        return result  # an HTTP error status: `sf` exits 1 but still reports the reply
    if done.returncode != 0 or reply.get("status", 0) != 0:
        message = reply.get("message") or reply.get("name") or "no message"
        raise SfCliError(f"`sf {args[0]} {args[1]}` failed: {message}")
    return reply.get("result")


def _is_http_reply(result: Any) -> bool:
    """`sf api request rest --json` reports `{statusCode, headers, body}`, not the bare body."""
    return isinstance(result, dict) and isinstance(result.get("statusCode"), int)


def _rest_errors(result: Any) -> str | None:
    """A REST error body is a list of {errorCode, message}."""
    if (
        isinstance(result, list)
        and result
        and isinstance(result[0], dict)
        and "errorCode" in result[0]
    ):
        return "; ".join(f"{e.get('errorCode')}: {e.get('message')}" for e in result)
    return None


def _checked_id(value: str) -> str:
    if not _ID.fullmatch(value):
        raise SfCliError(f"not a Salesforce id: {value!r}")
    return value


class SfCliFiles:
    """`FileChanges` through the owner's `sf` session, in the org `target_org` names."""

    def __init__(
        self, target_org: str, *, api_version: str = API_VERSION, runner: Runner = run_sf
    ) -> None:
        if not _ALIAS.fullmatch(target_org):
            raise SfCliError("--target-org must name the org alias or username to change")
        self.target_org = target_org
        self.api_version = api_version
        self._run = runner
        self._record_ids: dict[str, str] = {}

    # -- plumbing --------------------------------------------------------------------------------

    def _query(self, soql: str) -> list[dict[str, Any]]:
        result = self._run(
            ["data", "query", "--query", soql, "--target-org", self.target_org], None
        )
        if not isinstance(result, dict) or not isinstance(result.get("records"), list):
            raise SfCliError("`sf data query` answered without records")
        return list(result["records"])

    def _rest(self, method: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        url = f"/services/data/{self.api_version}/{path}"
        args = ["api", "request", "rest", url, "--method", method, "--target-org", self.target_org]
        result = self._run(args, body)
        if not _is_http_reply(result):
            raise SfCliError(f"{method} {path}: `sf api request rest` gave no HTTP status")
        status, reply = result["statusCode"], result.get("body")
        if not 200 <= status < 300:
            error = _rest_errors(reply)
            raise SfCliError(f"{method} {path}: HTTP {status}" + (f", {error}" if error else ""))
        return reply

    def _delete(self, sobject: str, record_id: str) -> None:
        """`sf data delete record`: `api request rest` refuses a non-GET request without a
        body (plugin-api, found live on 2026-12-06), and a DELETE has none."""
        result = self._run(
            [
                "data",
                "delete",
                "record",
                "--sobject",
                sobject,
                "--record-id",
                _checked_id(record_id),
                "--target-org",
                self.target_org,
            ],
            None,
        )
        if not isinstance(result, dict) or result.get("success") is not True:
            raise SfCliError(f"deleting {sobject} {record_id} didn't report success")

    def _contract(self, contract_id: str) -> str:
        if contract_id not in self._record_ids:
            rows = self._query(
                "SELECT Id FROM Contract "
                f"WHERE Gawe_Contract_Id__c = {soql_literal(contract_id)} LIMIT 2"
            )
            if len(rows) != 1:
                raise SfCliError(f"{contract_id}: expected one Contract, found {len(rows)}")
            self._record_ids[contract_id] = _checked_id(str(rows[0]["Id"]))
        return self._record_ids[contract_id]

    def _document_of(self, version_id: str) -> str:
        rows = self._query(
            "SELECT ContentDocumentId FROM ContentVersion "
            f"WHERE Id = {soql_literal(_checked_id(version_id))}"
        )
        if len(rows) != 1:
            raise SfCliError(f"version {version_id} not found after creating it")
        return _checked_id(str(rows[0]["ContentDocumentId"]))

    def _created_id(self, result: Any) -> str:
        if not isinstance(result, dict) or not result.get("success") or "id" not in result:
            raise SfCliError("the create didn't report success")
        return _checked_id(str(result["id"]))

    # -- FileChanges -----------------------------------------------------------------------------

    def org_id(self) -> str:
        rows = self._query("SELECT Id FROM Organization")
        if len(rows) != 1:
            raise SfCliError("the org didn't say which org it is")
        return str(rows[0]["Id"])

    def attach(self, contract_id: str, data: bytes, file_type: str, title: str) -> str:
        extension = EXTENSIONS.get(file_type)
        if extension is None:
            raise SfCliError(f"no file extension for {file_type!r}")
        result = self._rest(
            "POST",
            "sobjects/ContentVersion",
            {
                "Title": title,
                "PathOnClient": f"{title}.{extension}",
                "VersionData": base64.b64encode(data).decode("ascii"),
                "FirstPublishLocationId": self._contract(contract_id),
            },
        )
        return self._document_of(self._created_id(result))

    def latest_version(self, document_id: str) -> str:
        rows = self._query(
            "SELECT Id FROM ContentVersion "
            f"WHERE ContentDocumentId = {soql_literal(_checked_id(document_id))} "
            "AND IsLatest = true"
        )
        if len(rows) != 1:
            raise SfCliError(f"{document_id}: no latest version")
        return _checked_id(str(rows[0]["Id"]))

    def new_version(self, document_id: str, data: bytes) -> str:
        rows = self._query(
            "SELECT PathOnClient FROM ContentVersion "
            f"WHERE ContentDocumentId = {soql_literal(_checked_id(document_id))} "
            "AND IsLatest = true"
        )
        if len(rows) != 1:
            raise SfCliError(f"{document_id}: no latest version")
        result = self._rest(
            "POST",
            "sobjects/ContentVersion",
            {
                "ContentDocumentId": document_id,
                "PathOnClient": rows[0]["PathOnClient"],
                "VersionData": base64.b64encode(data).decode("ascii"),
            },
        )
        return self._created_id(result)

    def link(self, contract_id: str, document_id: str) -> None:
        self._created_id(
            self._rest(
                "POST",
                "sobjects/ContentDocumentLink",
                {
                    "ContentDocumentId": _checked_id(document_id),
                    "LinkedEntityId": self._contract(contract_id),
                    "ShareType": "V",
                },
            )
        )

    def unlink(self, contract_id: str, document_id: str) -> None:
        rows = self._query(
            "SELECT Id FROM ContentDocumentLink "
            f"WHERE ContentDocumentId = {soql_literal(_checked_id(document_id))} "
            f"AND LinkedEntityId = {soql_literal(self._contract(contract_id))}"
        )
        if len(rows) != 1:
            raise SfCliError(f"{document_id} isn't linked to {contract_id}")
        self._delete("ContentDocumentLink", str(rows[0]["Id"]))

    def linked_titles(self, contract_id: str) -> dict[str, str]:
        rows = self._query(
            "SELECT ContentDocumentId, ContentDocument.Title FROM ContentDocumentLink "
            f"WHERE LinkedEntityId = {soql_literal(self._contract(contract_id))}"
        )
        return {
            str(r["ContentDocumentId"]): str((r.get("ContentDocument") or {}).get("Title") or "")
            for r in rows
        }

    def named(self, contract_id: str) -> str | None:
        rows = self._query(
            f"SELECT {DOCUMENT_FIELD} FROM Contract "
            f"WHERE Id = {soql_literal(self._contract(contract_id))}"
        )
        value = rows[0].get(DOCUMENT_FIELD) if len(rows) == 1 else None
        return None if value in (None, "") else str(value)

    def name(self, contract_id: str, document_id: str | None) -> None:
        value = None if document_id is None else _checked_id(document_id)
        self._rest(
            "PATCH", f"sobjects/Contract/{self._contract(contract_id)}", {DOCUMENT_FIELD: value}
        )

    def delete(self, document_id: str) -> None:
        self._delete("ContentDocument", document_id)


def checked_files(files: SfCliFiles, clm: SalesforceCLM) -> SfCliFiles:
    """The driver, once its org is shown to be the one GAWE's credential reaches. `clm` must
    have run `check_org()`. Raises before anything is changed otherwise."""
    if clm.org is None or org_identity(files.org_id()) != clm.org:
        raise SfCliError(
            f"--target-org {files.target_org} isn't the org GAWE's credential reaches; "
            "nothing was changed"
        )
    return files
