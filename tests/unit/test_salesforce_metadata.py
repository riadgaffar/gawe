"""M31 S2: what GAWE ships for the org agrees with what the connector reads and the fake does.

The org's own Apex tests (run by Salesforce on every deploy) prove the endpoint and trigger; these
keep the three sides from drifting:
- the metadata in `connectors/salesforce`;
- the connector in `gawe.connectors.salesforce`;
- the fake the offline tests use.
"""

import io
import re
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from gawe.connectors.salesforce import __main__ as cli
from gawe.connectors.salesforce.client import SalesforceClient
from gawe.connectors.salesforce.connector import (
    FIELDS,
    OPERATION_FIELDS,
    OPERATION_OBJECT,
    RATING_ENDPOINT,
    REVISION,
)
from gawe.connectors.salesforce.fake import FakeSalesforce, fake_config
from gawe.connectors.salesforce.seed import SCRIPT, SEED_FILE

ROOT = (
    Path(__file__).resolve().parents[2]
    / "connectors"
    / "salesforce"
    / "force-app"
    / "main"
    / "default"
)
NS = {"m": "http://soap.sforce.com/2006/04/metadata"}


def field(obj: str, name: str) -> ET.Element:
    path = ROOT / "objects" / obj / "fields" / f"{name}.field-meta.xml"
    assert path.exists(), f"{obj}.{name} is read by GAWE but not shipped"
    return ET.parse(path).getroot()


def flag(element: ET.Element, tag: str) -> str | None:
    found = element.find(f"m:{tag}", NS)
    return None if found is None else found.text


def test_every_contract_field_the_connector_reads_is_shipped() -> None:
    for name in [*FIELDS.values(), REVISION]:
        field("Contract", name)
    key = field("Contract", "Gawe_Contract_Id__c")
    assert flag(key, "unique") == "true" and flag(key, "externalId") == "true"


def test_the_operation_log_is_keyed_uniquely_by_gawes_key() -> None:
    assert (ROOT / "objects" / OPERATION_OBJECT / f"{OPERATION_OBJECT}.object-meta.xml").exists()
    for name in OPERATION_FIELDS:
        field(OPERATION_OBJECT, name)
    key = field(OPERATION_OBJECT, "Gawe_Key__c")
    assert [flag(key, t) for t in ("unique", "externalId", "required")] == ["true"] * 3


def test_the_trigger_moves_the_revision_on_every_insert_and_update() -> None:
    source = (ROOT / "triggers" / "GaweContractRevision.trigger").read_text()
    assert "on Contract (before insert, before update)" in source
    assert "c.Gawe_Revision__c = (before == null ? 0 : before) + 1;" in source
    meta = ET.parse(ROOT / "triggers" / "GaweContractRevision.trigger-meta.xml").getroot()
    assert flag(meta, "status") == "Active"


def test_the_endpoint_is_where_the_connector_writes_and_returns_what_it_reads() -> None:
    source = (ROOT / "classes" / "GaweRatingEndpoint.cls").read_text()
    assert f"@RestResource(urlMapping='/{RATING_ENDPOINT}')" in source
    assert "FOR UPDATE" in source and "Database.setSavepoint()" in source
    # Every key the connector or the read-back reads from an operation is written by the Apex.
    for key in (
        "contract_id",
        "record",
        "operation_key",
        "result_version",
        "risk_level",
        "summary",
        "assessment_id",
        "restored",
        "restore_id",
    ):
        assert re.search(rf"'{key}'", source), key
    # The same refusals the fake gives and the connector maps.
    for error in ("record_changed", "contract_not_found"):
        assert f"'error' => '{error}'" in source
    tests = (ROOT / "classes" / "GaweRatingEndpointTest.cls").read_text()
    assert tests.count("@IsTest\n    static void") >= 6


def test_the_integration_user_can_read_and_call_the_endpoint_and_nothing_else() -> None:
    root = ET.parse(ROOT / "permissionsets" / "Gawe_Integration.permissionset-meta.xml").getroot()
    for perm in root.findall("m:objectPermissions", NS):
        for right in ("allowCreate", "allowEdit", "allowDelete", "modifyAllRecords"):
            assert flag(perm, right) == "false", (flag(perm, "object"), right)
    readable = {
        flag(p, "field")
        for p in root.findall("m:fieldPermissions", NS)
        if flag(p, "readable") == "true"
    }
    assert all(flag(p, "editable") == "false" for p in root.findall("m:fieldPermissions", NS))
    for name in [*FIELDS.values(), REVISION]:
        assert f"Contract.{name}" in readable
    for name in OPERATION_FIELDS:
        if name != "Gawe_Key__c":  # required, so always readable; Salesforce refuses listing it
            assert f"{OPERATION_OBJECT}.{name}" in readable
    classes = [flag(c, "apexClass") for c in root.findall("m:classAccesses", NS)]
    assert sorted(classes) == ["GaweOrgEndpoint", "GaweRatingEndpoint"]


def test_the_seed_script_is_current_and_names_every_sample_contract() -> None:
    out = io.StringIO()
    assert cli.main(["seed-apex", "--check"], out) == 0, (
        "run: python -m gawe.connectors.salesforce seed-apex"
    )
    script = SCRIPT.read_text()
    import json

    for c in json.loads(SEED_FILE.read_text())["contracts"]:
        assert f"Gawe_Contract_Id__c = '{c['contract_id']}'" in script
    assert "upsert contracts Gawe_Contract_Id__c;" in script


def test_the_smoke_check_reads_and_writes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSalesforce(
        {
            "C-1001": {"contract_id": "C-1001", "deal_value": 45000},
            "C-1002": {"contract_id": "C-1002", "deal_value": 250000},
        }
    )
    monkeypatch.setattr(cli.SalesforceConfig, "from_env", staticmethod(fake_config))
    monkeypatch.setattr(
        cli, "SalesforceClient", lambda config: SalesforceClient(config, transport=fake.transport())
    )
    out = io.StringIO()
    assert cli.main(["check"], out) == 0
    text = out.getvalue()
    assert "C-1001: deal value 45000, revision 1" in text and "2 contracts" in text
    assert all(method == "GET" or path.endswith("/token") for method, path in fake.requests)
    assert fake.operations == {}


def test_the_smoke_check_says_when_the_org_isnt_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeSalesforce({})
    monkeypatch.setattr(cli.SalesforceConfig, "from_env", staticmethod(fake_config))
    monkeypatch.setattr(
        cli, "SalesforceClient", lambda config: SalesforceClient(config, transport=fake.transport())
    )
    out = io.StringIO()
    assert cli.main(["check"], out) == 1
    assert "the org isn't ready: contract_not_found" in out.getvalue()


def test_the_admin_can_edit_gawes_fields_but_not_the_revision_or_the_log() -> None:
    root = ET.parse(ROOT / "permissionsets" / "Gawe_Admin.permissionset-meta.xml").getroot()
    fields = {flag(p, "field"): flag(p, "editable") for p in root.findall("m:fieldPermissions", NS)}
    assert fields["Contract.Gawe_Revision__c"] == "false"  # only the trigger moves it
    assert fields["Contract.Deal_Value__c"] == "true"  # to change a contract by hand (S5)
    assert all(v == "false" for k, v in fields.items() if k.startswith(f"{OPERATION_OBJECT}."))
    (log,) = root.findall("m:objectPermissions", NS)
    assert flag(log, "object") == OPERATION_OBJECT and flag(log, "allowEdit") == "false"


def test_the_integration_permission_set_has_no_license_field() -> None:
    # Salesforce refuses to change a permission set's license once it exists ("License can't be
    # updated"), and the org's was created without one. The user's permission set license is
    # what lets it read Contract (docs/salesforce.md, step 5).
    root = ET.parse(ROOT / "permissionsets" / "Gawe_Integration.permissionset-meta.xml").getroot()
    assert root.find("m:license", NS) is None
    assert (
        "BadRequestException extends Exception"
        in (ROOT / "classes" / "GaweRatingEndpoint.cls").read_text()
    )


def test_the_org_endpoint_reports_two_fields_where_the_connector_asks() -> None:
    from gawe.connectors.salesforce.connector import ORG_ENDPOINT

    source = (ROOT / "classes" / "GaweOrgEndpoint.cls").read_text()
    assert f"@RestResource(urlMapping='/{ORG_ENDPOINT}')" in source and "@HttpGet" in source
    assert "'organization_type' => org.OrganizationType" in source
    assert "'is_sandbox' => org.IsSandbox" in source
    assert (ROOT / "classes" / "GaweOrgEndpointTest.cls").exists()
