"""An in-process fake of the Salesforce endpoints GAWE uses (M31, D8), for tests with no org.

It answers the token endpoint, the SOQL queries the connector sends, and GAWE's Apex rating
endpoint, as an httpx transport. The endpoint does what the Apex class in
`connectors/salesforce/force-app` does (M31 S2), in one step:
- a repeated key returns the first operation;
- a contract that isn't there, or whose revision moved, is refused and nothing is written;
- otherwise the operation is recorded, the rating changed and the revision bumped.

Files (M37 D8): each contract has a record id; files have versions and links, and the Contract's
`Gawe_Document_Id__c` may name one. The test hooks stand in for an admin's changes, and each one
does what the shipped triggers do: a new version, a link added or removed, a file deleted or the
named file changed moves every affected contract's revision. `file_triggers` holds the trigger
paths that are deployed (`FILE_TRIGGERS`); removing one stands for an org where that path is
missing or broken, which the `document_bound` probe must catch on its own. The download streams
the version's bytes; `reported_sizes` lets a test make the org lie about a size.

Faults are switches on the fake: a dropped reply after the write was applied, a 5xx, an expired
token. It proves GAWE's client and connector speak the protocol as designed; only the real org,
in the live tests and probes, proves Salesforce behaves that way.
"""

import hashlib
import itertools
import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from gawe.connectors.salesforce.config import SalesforceConfig
from gawe.connectors.salesforce.connector import FIELDS, ORG_ENDPOINT, RATING_ENDPOINT, REVISION
from gawe.connectors.salesforce.documents import DOCUMENT_FIELD

INSTANCE = "https://gawe-test-dev-ed.develop.my.salesforce.com"
CLIENT_ID = "fake-client-id"
CLIENT_SECRET = "fake-client-secret-not-real"
_CONTRACT_BY_ID = re.compile(r"FROM Contract WHERE Gawe_Contract_Id__c = '([^']*)' LIMIT 2$")
_ALL_CONTRACTS = re.compile(r"FROM Contract WHERE Gawe_Contract_Id__c != null$")
_LINKS = re.compile(r"FROM ContentDocumentLink WHERE LinkedEntityId = '([^']*)'$")
_LATEST_VERSION = re.compile(
    r"FROM ContentVersion WHERE ContentDocumentId = '([^']*)' AND IsLatest = true$"
)
_VERSION_DATA = re.compile(
    r"/services/data/v\d+\.0/sobjects/ContentVersion/([A-Za-z0-9]+)/VersionData"
)
_OPERATION_BY_KEY = re.compile(
    r"FROM Gawe_Rating_Operation__c WHERE Gawe_Key__c = '([^']*)'(?: LIMIT 1)?$"
)


def fake_config() -> SalesforceConfig:
    return SalesforceConfig(INSTANCE, CLIENT_ID, CLIENT_SECRET)


# The paths GaweDocumentRevisions covers, one per trigger event.
FILE_TRIGGERS = ("new_version", "link_insert", "link_delete", "document_delete")


class FakeSalesforce:
    def __init__(self, contracts: Mapping[str, Mapping[str, Any]]) -> None:
        self._ids = itertools.count(1)
        self.contracts: dict[str, dict[str, Any]] = {}
        for contract_id, record in contracts.items():
            row = {FIELDS[k]: v for k, v in record.items() if k in FIELDS}
            row[REVISION] = 1
            row["Id"] = self._new_id("800")
            row[DOCUMENT_FIELD] = None
            self.contracts[contract_id] = row
        # Files (M37): document id -> {"latest": version id, "versions": {id: (bytes, type)}}.
        self.files: dict[str, dict[str, Any]] = {}
        self.links: set[tuple[str, str]] = set()  # (contract record id, document id)
        self.hidden_links: set[tuple[str, str]] = set()  # links GAWE's user can't see
        self.unreadable_files: set[str] = set()  # files whose versions GAWE's user can't read
        self.reported_sizes: dict[str, int] = {}  # version id -> a size the org reports instead
        self.file_triggers: set[str] = set(FILE_TRIGGERS)
        self.downloads: list[str] = []
        self.operations: dict[str, dict[str, Any]] = {}
        self.tokens: set[str] = set()
        self.token_requests = 0
        self.requests: list[tuple[str, str]] = []
        # Faults.
        self.drop_reply_after_write = False
        self.fail_next_with: int | None = None
        self.expire_tokens = False
        # What the org says it is (GaweOrgEndpoint).
        self.organization_type = "Developer Edition"
        self.is_sandbox = False
        self.organization_id = "00D000000000001AAA"

    # -- test hooks ----------------------------------------------------------------------------

    def edit(self, contract_id: str, **fields: Any) -> int:
        """Another user changes the contract; the trigger bumps its revision. Returns it."""
        row = self.contracts[contract_id]
        for name, value in fields.items():
            row[FIELDS[name]] = value
        row[REVISION] += 1
        return int(row[REVISION])

    # -- files: what an admin does, and what the shipped triggers do about it (M37) ----------------

    def _new_id(self, prefix: str) -> str:
        """An 18-character id whose first 15 are unique, as Salesforce's are."""
        return f"{prefix}{next(self._ids):012d}AAA"

    def record_id(self, contract_id: str) -> str:
        return str(self.contracts[contract_id]["Id"])

    def _bump(self, record_ids: set[str]) -> None:
        for row in self.contracts.values():
            if row["Id"] in record_ids:
                row[REVISION] += 1

    def _linked(self, document_id: str) -> set[str]:
        return {rid for rid, did in self.links if did == document_id}

    def attach(
        self, contract_id: str, data: bytes, file_type: str = "TEXT", title: str | None = None
    ) -> str:
        """A new file, published to the contract: a version and a link. Returns its id."""
        document_id = self._new_id("069")
        self.files[document_id] = {"latest": "", "versions": {}, "title": title or "file"}
        self.new_version(document_id, data, file_type)  # no links yet: nothing to move
        self.link(contract_id, document_id)
        return document_id

    def new_version(self, document_id: str, data: bytes, file_type: str | None = None) -> str:
        file = self.files[document_id]
        version_id = self._new_id("068")
        kind = file_type or file["versions"][file["latest"]][1]
        file["versions"][version_id] = (data, kind)
        file["latest"] = version_id
        if "new_version" in self.file_triggers:  # ContentVersion after insert
            self._bump(self._linked(document_id))
        return version_id

    def link(self, contract_id: str, document_id: str) -> None:
        rid = self.record_id(contract_id)
        self.links.add((rid, document_id))
        if "link_insert" in self.file_triggers:  # ContentDocumentLink after insert
            self._bump({rid})

    def unlink(self, contract_id: str, document_id: str) -> None:
        rid = self.record_id(contract_id)
        self.links.discard((rid, document_id))
        if "link_delete" in self.file_triggers:  # ContentDocumentLink after delete
            self._bump({rid})

    def delete(self, document_id: str) -> None:
        linked = self._linked(document_id)
        if "document_delete" in self.file_triggers:  # ContentDocument before delete
            self._bump(linked)
        self.links = {(rid, did) for rid, did in self.links if did != document_id}
        del self.files[document_id]

    def linked_titles(self, contract_id: str) -> dict[str, str]:
        rid = self.record_id(contract_id)
        return {did: self.files[did]["title"] for r, did in sorted(self.links) if r == rid}

    def org_id(self) -> str:
        """Which org an admin's changes go to (`FileChanges`)."""
        return self.organization_id

    def named(self, contract_id: str) -> str | None:
        value = self.contracts[contract_id][DOCUMENT_FIELD]
        return None if value is None else str(value)

    def name(self, contract_id: str, document_id: str | None) -> None:
        """An admin sets `Gawe_Document_Id__c`: a Contract update, so the revision moves."""
        row = self.contracts[contract_id]
        row[DOCUMENT_FIELD] = document_id
        row[REVISION] += 1

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    # -- endpoints -----------------------------------------------------------------------------

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if self.fail_next_with is not None:
            status, self.fail_next_with = self.fail_next_with, None
            return httpx.Response(status, json=[{"errorCode": "SERVER_ERROR"}])
        if path == "/services/oauth2/token":
            return self._token(request)
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or auth[7:] not in self.tokens:
            return httpx.Response(401, json=[{"errorCode": "INVALID_SESSION_ID"}])
        if self.expire_tokens:
            self.expire_tokens = False
            self.tokens.clear()
            return httpx.Response(401, json=[{"errorCode": "INVALID_SESSION_ID"}])
        if request.method == "GET" and re.fullmatch(r"/services/data/v\d+\.0/query", path):
            return self._query(request)
        if request.method == "GET" and (match := _VERSION_DATA.fullmatch(path)):
            return self._version_data(match.group(1))
        if request.method == "GET" and path == f"/services/apexrest/{ORG_ENDPOINT}":
            org = {
                "organization_type": self.organization_type,
                "is_sandbox": self.is_sandbox,
                "organization_id": self.organization_id,
            }
            return httpx.Response(200, json=org)
        if request.method == "POST" and path == f"/services/apexrest/{RATING_ENDPOINT}":
            return self._rating(json.loads(request.content))
        return httpx.Response(404, json=[{"errorCode": "NOT_FOUND"}])

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if (
            form.get("grant_type") != "client_credentials"
            or form.get("client_id") != CLIENT_ID
            or form.get("client_secret") != CLIENT_SECRET
        ):
            return httpx.Response(400, json={"error": "invalid_client"})
        self.token_requests += 1
        token = f"token-{self.token_requests}"
        self.tokens.add(token)
        return httpx.Response(200, json={"access_token": token, "instance_url": INSTANCE})

    def _query(self, request: httpx.Request) -> httpx.Response:
        soql = unquote(parse_qs(urlsplit(str(request.url)).query)["q"][0])
        if match := _CONTRACT_BY_ID.search(soql):
            rows = [r for cid, r in self.contracts.items() if cid == match.group(1)]
        elif match := _LINKS.search(soql):
            rows = [
                {"ContentDocumentId": did}
                for rid, did in sorted(self.links)
                if rid == match.group(1) and (rid, did) not in self.hidden_links
            ]
        elif match := _LATEST_VERSION.search(soql):
            rows = self._latest(match.group(1))
        elif _ALL_CONTRACTS.search(soql):
            rows = list(self.contracts.values())
        elif match := _OPERATION_BY_KEY.search(soql):
            operation = self.operations.get(match.group(1))
            rows = [] if operation is None else [operation]
        else:
            return httpx.Response(400, json=[{"errorCode": "MALFORMED_QUERY"}])
        records = [{"attributes": {"type": "x"}, **dict(r)} for r in rows]
        return httpx.Response(
            200, json={"totalSize": len(records), "done": True, "records": records}
        )

    def _latest(self, document_id: str) -> list[dict[str, Any]]:
        file = self.files.get(document_id)
        if file is None or document_id in self.unreadable_files:
            return []
        version_id = file["latest"]
        data, kind = file["versions"][version_id]
        return [
            {
                "Id": version_id,
                "ContentDocumentId": document_id,
                "ContentSize": self.reported_sizes.get(version_id, len(data)),
                "FileType": kind,
                "Checksum": hashlib.md5(data).hexdigest(),  # noqa: S324 - Salesforce's checksum
            }
        ]

    def _version_data(self, version_id: str) -> httpx.Response:
        for document_id, file in self.files.items():
            if version_id in file["versions"] and document_id not in self.unreadable_files:
                self.downloads.append(version_id)
                return httpx.Response(200, content=file["versions"][version_id][0])
        return httpx.Response(404, json=[{"errorCode": "NOT_FOUND"}])

    def _rating(self, body: Mapping[str, Any]) -> httpx.Response:
        key = str(body["key"])
        if key in self.operations:  # a repeat: the first result, nothing changes
            return httpx.Response(200, json={"status": "duplicate", "operation": self._op(key)})
        row = self.contracts.get(str(body["contract_id"]))
        if row is None:
            return httpx.Response(404, json={"error": "contract_not_found"})
        if str(row[REVISION]) != str(body["contract_version"]):
            return httpx.Response(
                409, json={"error": "record_changed", "revision": str(row[REVISION])}
            )
        rating = body.get("rating")
        if rating is None:
            row[FIELDS["risk_level"]] = None
            row[FIELDS["risk_summary"]] = None
        else:
            row[FIELDS["risk_level"]] = rating["risk_level"]
            row[FIELDS["risk_summary"]] = rating["summary"]
        row[REVISION] += 1
        record: dict[str, Any] = {
            "contract_id": body["contract_id"],
            "record": {"contract_version": str(body["contract_version"])},
            "operation_key": key,
            "result_version": str(row[REVISION]),
        }
        if body["action"] == "set":
            record |= {
                "risk_level": rating["risk_level"] if rating else None,
                "summary": rating["summary"] if rating else None,
                "assessment_id": f"as-{key[:12]}",
            }
        else:
            record |= {"restored": rating, "restore_id": f"rs-{key[:12]}"}
        self.operations[key] = {
            "Gawe_Key__c": key,
            "Gawe_Record__c": json.dumps(record, sort_keys=True),
            "Gawe_Result_Version__c": record["result_version"],
        }
        if self.drop_reply_after_write:
            self.drop_reply_after_write = False
            raise httpx.ReadTimeout("reply lost after the write was applied")
        return httpx.Response(200, json={"status": "accepted", "operation": record})

    def _op(self, key: str) -> dict[str, Any]:
        return dict(json.loads(self.operations[key]["Gawe_Record__c"]))
