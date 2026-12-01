"""An in-process fake of the Salesforce endpoints GAWE uses (M31, D8), for tests with no org.

It answers the token endpoint, the SOQL queries the connector sends, and GAWE's Apex rating
endpoint, as an httpx transport. The endpoint does what the Apex class in
`connectors/salesforce/force-app` does (M31 S2), in one step:
- a repeated key returns the first operation;
- a contract that isn't there, or whose revision moved, is refused and nothing is written;
- otherwise the operation is recorded, the rating changed and the revision bumped.

Faults are switches on the fake: a dropped reply after the write was applied, a 5xx, an expired
token. It proves GAWE's client and connector speak the protocol as designed; only the real org,
in the live tests and probes, proves Salesforce behaves that way.
"""

import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

from gawe.connectors.salesforce.config import SalesforceConfig
from gawe.connectors.salesforce.connector import FIELDS, ORG_ENDPOINT, RATING_ENDPOINT, REVISION

INSTANCE = "https://gawe-test-dev-ed.develop.my.salesforce.com"
CLIENT_ID = "fake-client-id"
CLIENT_SECRET = "fake-client-secret-not-real"
_CONTRACT_BY_ID = re.compile(r"FROM Contract WHERE Gawe_Contract_Id__c = '([^']*)' LIMIT 2$")
_ALL_CONTRACTS = re.compile(r"FROM Contract WHERE Gawe_Contract_Id__c != null$")
_OPERATION_BY_KEY = re.compile(
    r"FROM Gawe_Rating_Operation__c WHERE Gawe_Key__c = '([^']*)'(?: LIMIT 1)?$"
)


def fake_config() -> SalesforceConfig:
    return SalesforceConfig(INSTANCE, CLIENT_ID, CLIENT_SECRET)


class FakeSalesforce:
    def __init__(self, contracts: Mapping[str, Mapping[str, Any]]) -> None:
        self.contracts: dict[str, dict[str, Any]] = {}
        for contract_id, record in contracts.items():
            row = {FIELDS[k]: v for k, v in record.items() if k in FIELDS}
            row[REVISION] = 1
            self.contracts[contract_id] = row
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

    # -- test hooks ----------------------------------------------------------------------------

    def edit(self, contract_id: str, **fields: Any) -> int:
        """Another user changes the contract; the trigger bumps its revision. Returns it."""
        row = self.contracts[contract_id]
        for name, value in fields.items():
            row[FIELDS[name]] = value
        row[REVISION] += 1
        return int(row[REVISION])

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
        if request.method == "GET" and path == f"/services/apexrest/{ORG_ENDPOINT}":
            org = {"organization_type": self.organization_type, "is_sandbox": self.is_sandbox}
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
