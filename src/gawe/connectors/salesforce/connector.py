"""Contract records and ratings in a Salesforce org (M31).

The same interface as `MockCLM` for what contract review uses. Contracts are the standard
Contract object with GAWE's fields; a contract's revision is `Gawe_Revision__c`, which a trigger
in the org bumps on every update by anyone, so a change that restores earlier content still moves
it. A rating is written or restored only through GAWE's Apex endpoint, which in one transaction:
- locks the contract;
- compares the revision;
- records the operation under GAWE's key (unique, so a repeat returns the first result);
- changes the rating.

Each operation is read back by that key from `Gawe_Rating_Operation__c`.

`GUARANTEES` holds only what the probes have shown for this org (M31 S4); it starts empty, so
contract review makes every write here prepare-only until then (M22).
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from gawe.connectors.base import ConnectorError
from gawe.connectors.credentials import Credential, authorize
from gawe.connectors.salesforce.client import SalesforceClient, SalesforceError, soql_literal
from gawe.connectors.salesforce.config import SalesforceConfigError
from gawe.connectors.salesforce.documents import SYSTEM, SalesforceDocuments
from gawe.core.record_changes import SnapshotSpec

# The Apex endpoints GAWE ships (connectors/salesforce/force-app, M31 S2, S3), by version.
RATING_ENDPOINT = "gawe/v1/rating"
ORG_ENDPOINT = "gawe/v1/org"
SAFE_ORG_TYPES = frozenset({"Developer Edition"})

# Contract fields as GAWE names them -> the org's API names.
FIELDS: Mapping[str, str] = {
    "contract_id": "Gawe_Contract_Id__c",
    "title": "Gawe_Title__c",
    "counterparty": "Gawe_Counterparty__c",
    "counterparty_contact": "Gawe_Counterparty_Contact__c",
    "deal_value": "Deal_Value__c",
    "status": "Gawe_Status__c",
    "risk_level": "Gawe_Risk_Level__c",
    "risk_summary": "Gawe_Risk_Summary__c",
}
REVISION = "Gawe_Revision__c"

# The guarantees the probes test (M31 S4), and which of them each rating tool version relies on.
# A tool version is declared with a guarantee only if the recorded probe run passed it.
PROBED = ("idempotent_by_key", "authoritative_readback", "conditional_write", "reversible")
TOOL_GUARANTEES: Mapping[tuple[str, str], tuple[str, ...]] = {
    ("crm.write_assessment", "3.0.0"): PROBED,
    ("crm.write_assessment", "4.0.0"): PROBED,
    ("crm.restore_assessment", "1.0.0"): PROBED[:3],
    ("crm.restore_assessment", "2.0.0"): PROBED[:3],
}
# The last recorded probe run (`python -m bench connector-probes salesforce --record`).
PROOF_FILE = Path(__file__).with_name("proved.json")


def load_proof(path: Path = PROOF_FILE) -> dict[str, Any] | None:
    if not path.exists():
        return None
    proof = json.loads(path.read_text(encoding="utf-8"))
    return proof if isinstance(proof, dict) else None


# M37 D8: the probe showing every file change moves the contract's revision. Without it, startup
# in Salesforce mode refuses: a rating with no checked document has nothing safe to prepare.
DOCUMENT_PROBE = "document_bound"
# Which probes a proof ran (M37): a proof from an earlier set of probes declares nothing.
PROBE_VERSION = "gawe.salesforce.probes.v2"
_ORG_ID = re.compile(r"^00D[A-Za-z0-9]{12}(?:[A-Za-z0-9]{3})?$")


def org_identity(organization_id: str) -> str:
    """A stable name for one org that doesn't publish it: a hash of its 15-character id."""
    return "sha256:" + hashlib.sha256(organization_id[:15].encode()).hexdigest()


def proof_applies(proof: Mapping[str, Any] | None, org: str | None) -> bool:
    """A proof counts only in the org it was recorded in (M37), from a checked org, by the
    current probes. Org type alone isn't enough: two Developer Edition orgs look the same."""
    return bool(
        proof
        and org
        and proof.get("org_check") is not None
        and proof.get("org") == org
        and proof.get("probe_version") == PROBE_VERSION
    )


def document_bound_proved(proof: Mapping[str, Any] | None, org: str | None) -> bool:
    if not proof_applies(proof, org):
        return False
    assert proof is not None
    return dict(proof.get("guarantees", {})).get(DOCUMENT_PROBE) == "pass"


def proved_guarantees(
    proof: Mapping[str, Any] | None, org: str | None
) -> dict[tuple[str, str], frozenset[str]]:
    """What each rating tool version may declare: the guarantees it relies on that the recorded
    run passed. Nothing without a proof; nothing from an org that wasn't checked, from another
    org (`org` is this org's `org_identity`), or from an earlier set of probes."""
    if not proof_applies(proof, org):
        return {}
    assert proof is not None
    passed = {g for g, result in dict(proof.get("guarantees", {})).items() if result == "pass"}
    declared = {
        tool: frozenset(g for g in wanted if g in passed)
        for tool, wanted in TOOL_GUARANTEES.items()
    }
    return {tool: gs for tool, gs in declared.items() if gs}


OPERATION_OBJECT = "Gawe_Rating_Operation__c"
OPERATION_FIELDS = ("Gawe_Key__c", "Gawe_Record__c", "Gawe_Result_Version__c")


def _record(row: Mapping[str, Any]) -> tuple[dict[str, Any], str]:
    """GAWE's view of a Contract row: fields with a value, and the revision as text."""
    record: dict[str, Any] = {}
    for name, api in FIELDS.items():
        value = row.get(api)
        if value is None:
            continue
        if name == "deal_value":
            value = float(value)
            value = int(value) if value.is_integer() else value
        record[name] = value
    revision = row.get(REVISION)
    if revision is None:
        raise ConnectorError("revision_missing")  # the trigger isn't deployed
    return record, str(int(float(revision)))


@dataclass
class _Contracts:
    """Holds the snapshot spec M27's refusal observer sets (`observation_spec`)."""

    observation_spec: SnapshotSpec | None = None


class _Operations:
    """Operations recorded by the Apex endpoint, read by GAWE's key."""

    def __init__(self, client: SalesforceClient) -> None:
        self._client = client

    def read(self, key: str, now: datetime) -> dict[str, Any] | None:
        rows = self._client.query(
            f"SELECT {', '.join(OPERATION_FIELDS)} FROM {OPERATION_OBJECT} "
            f"WHERE Gawe_Key__c = {soql_literal(key)} LIMIT 1"
        )
        if not rows:
            return None
        data = json.loads(rows[0]["Gawe_Record__c"])
        if not isinstance(data, dict) or data.get("operation_key") != key:
            raise ConnectorError("operation_unreadable")
        return data


class _NoLegacy:
    """Writes from before record versions never went to Salesforce: nothing to read back."""

    def read(self, key: str, now: datetime) -> dict[str, Any] | None:
        return None


class SalesforceCLM:
    OPERATIONS: ClassVar[Mapping[str, str]] = {
        "get_contract": "contract:read",
        "write_assessment": "assessment:write",
        "set_assessment": "assessment:write",
        "restore_assessment": "assessment:restore",
    }
    RATING_FIELDS: ClassVar[tuple[str, str]] = ("risk_level", "risk_summary")

    DOCUMENT_SYSTEM: ClassVar[str] = SYSTEM

    def __init__(
        self,
        client: SalesforceClient,
        guarantees: Mapping[tuple[str, str], frozenset[str]] | None = None,
        *,
        document_bound: bool = False,
    ) -> None:
        self.client = client
        # M37: this org's identity, once `check_org` has asked it (see `org_identity`).
        self.org: str | None = None
        # M37: whether the recorded probe run showed file changes move the revision (D8).
        self.document_bound = document_bound
        self.documents = SalesforceDocuments(client)
        # What the probes proved for this org (S4). Empty: every write here is prepare-only.
        self.GUARANTEES: Mapping[tuple[str, str], frozenset[str]] = dict(guarantees or {})
        self.operations = _Operations(client)
        self.legacy_operations = _NoLegacy()
        self.contracts = _Contracts()

    @classmethod
    def from_proof(
        cls, client: SalesforceClient, proof: Mapping[str, Any] | None = None
    ) -> "SalesforceCLM":
        """The connector declaring what the recorded probe run proved (`proved.json`) in this
        org. It asks the org what it is first (`check_org`), which also refuses production."""
        proof = proof if proof else load_proof()
        clm = cls(client)
        clm.check_org()
        clm.GUARANTEES = proved_guarantees(proof, clm.org)
        clm.document_bound = document_bound_proved(proof, clm.org)
        return clm

    def authorize(self, credential: Credential, operation: str) -> None:
        authorize(self, credential, operation)

    def check_org(self) -> str:
        """The second half of "never production" (D6): the org itself says it is a Developer
        Edition or a sandbox. Returns its type; refuses anything else, or no clear answer."""
        try:
            reply = self.client.get_apex(ORG_ENDPOINT)
        except SalesforceError as exc:
            raise SalesforceConfigError(
                f"the org didn't say what it is ({exc.code}); is GaweOrgEndpoint deployed?"
            ) from None
        kind = reply.get("organization_type") if isinstance(reply, dict) else None
        sandbox = reply.get("is_sandbox") if isinstance(reply, dict) else None
        org_id = reply.get("organization_id") if isinstance(reply, dict) else None
        if not isinstance(org_id, str) or not _ORG_ID.match(org_id):
            raise SalesforceConfigError(
                "the org didn't say which org it is; deploy the current GaweOrgEndpoint (M37)"
            )
        self.org = org_identity(org_id)
        if sandbox is True:
            return f"sandbox ({kind})"
        if sandbox is False and kind in SAFE_ORG_TYPES:
            return str(kind)
        raise SalesforceConfigError(
            f"GAWE only connects to Developer Edition or sandbox orgs; this org reports {kind!r}"
        )

    # -- reads ---------------------------------------------------------------------------------

    def _select(self, where: str) -> list[dict[str, Any]]:
        columns = ", ".join([*FIELDS.values(), REVISION])
        return self.client.query(f"SELECT {columns} FROM Contract WHERE {where}")

    def current_contract(self, contract_id: str) -> tuple[dict[str, Any], str]:
        """The full record and its revision, from one query."""
        rows = self._select(f"Gawe_Contract_Id__c = {soql_literal(contract_id)} LIMIT 2")
        if not rows:
            raise ConnectorError("contract_not_found")
        if len(rows) > 1:
            raise ConnectorError("contract_ambiguous")  # the external id must be unique
        return _record(rows[0])

    def get_contract(self, contract_id: str) -> dict[str, Any]:
        record, _ = self.current_contract(contract_id)
        return {k: v for k, v in record.items() if k not in self.RATING_FIELDS}

    def current_assessment(self, contract_id: str) -> tuple[dict[str, str] | None, str]:
        record, revision = self.current_contract(contract_id)
        if "risk_level" not in record:
            return None, revision
        return {
            "risk_level": record["risk_level"],
            "summary": record.get("risk_summary", ""),
        }, revision

    def contract_version(self, contract_id: str) -> str:
        _, revision = self.current_contract(contract_id)
        return revision

    def contract_ids(self) -> list[str]:
        """Every Contract with a GAWE id that GAWE's credential can query (M37 D10)."""
        return sorted(
            {str(r["Gawe_Contract_Id__c"]) for r in self._select("Gawe_Contract_Id__c != null")}
        )

    def deal_values(self) -> dict[str, float]:
        """Every GAWE contract's deal value, from the org (never from a document)."""
        rows = self._select("Gawe_Contract_Id__c != null")
        return {
            str(r["Gawe_Contract_Id__c"]): float(r["Deal_Value__c"])
            for r in rows
            if r.get("Deal_Value__c") is not None
        }

    # -- writes, through the endpoint ----------------------------------------------------------

    def _write(self, body: Mapping[str, Any]) -> dict[str, Any]:
        try:
            status, reply = self.client.post_apex(RATING_ENDPOINT, body)
        except SalesforceError as exc:
            if exc.status is not None and 400 <= exc.status < 500:
                raise ConnectorError(f"salesforce_{exc.code}") from None
            raise  # unreachable or 5xx: maybe accepted; the executor reads back by key
        if status == 200 and isinstance(reply.get("operation"), dict):
            operation = reply["operation"]
            if operation.get("operation_key") != body["key"]:
                raise ConnectorError("operation_mismatch")
            return dict(operation)
        code = reply.get("error")
        if code in {"record_changed", "contract_not_found"}:
            raise ConnectorError(code)  # refused before anything was written
        raise ConnectorError("salesforce_write_refused")

    def set_assessment(
        self, key: str, contract_id: str, risk_level: str, summary: str, *, contract_version: str
    ) -> dict[str, Any]:
        operation = self._write(
            {
                "key": key,
                "action": "set",
                "contract_id": contract_id,
                "contract_version": contract_version,
                "rating": {"risk_level": risk_level, "summary": summary},
            }
        )
        return {
            "assessment_id": operation["assessment_id"],
            "contract_id": operation["contract_id"],
            "risk_level": operation["risk_level"],
        }

    def restore_assessment(
        self,
        key: str,
        contract_id: str,
        prior: Mapping[str, str] | None,
        *,
        contract_version: str,
    ) -> dict[str, Any]:
        operation = self._write(
            {
                "key": key,
                "action": "restore",
                "contract_id": contract_id,
                "contract_version": contract_version,
                "rating": dict(prior) if prior is not None else None,
            }
        )
        return {
            "restore_id": operation["restore_id"],
            "contract_id": operation["contract_id"],
            "restored_level": (operation.get("restored") or {}).get("risk_level"),
        }
