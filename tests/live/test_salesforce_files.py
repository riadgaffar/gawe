"""M37 S6: GAWE reads exactly the file a person attached and named in Salesforce.

Run one file at a time by `scripts/sf_live_files.py`, which (with the owner's `sf` session)
attaches the file to C-1004, names it in `Gawe_Document_Id__c`, writes a manifest, runs this
test with `GAWE_LIVE_FILE_MANIFEST` pointing at it, and cleans up in a `finally`. GAWE's own
credential does everything here: choose, download, extract or refuse.

The manifest says which document and version were attached, their SHA-256, the type GAWE
should detect, and the expected outcome: `accepted` (optionally with marks), or a refusal code.
"""

import json
import os
from pathlib import Path
from typing import Any

import pytest

from gawe.apps import contract_review as cr
from gawe.connectors.salesforce import SalesforceClient, SalesforceCLM, SalesforceConfig
from gawe.core.sources import SourceError

MANIFEST = os.environ.get("GAWE_LIVE_FILE_MANIFEST")
pytestmark = pytest.mark.skipif(
    os.environ.get("GAWE_LIVE") != "1" or not SalesforceConfig.configured() or not MANIFEST,
    reason="run through scripts/sf_live_files.py, which attaches the file and writes the manifest",
)


@pytest.fixture(scope="module")
def manifest() -> dict[str, Any]:
    assert MANIFEST is not None
    data: dict[str, Any] = json.loads(Path(MANIFEST).read_text(encoding="utf-8"))
    return data


@pytest.fixture(scope="module")
def clm() -> SalesforceCLM:
    connector = SalesforceCLM.from_proof(SalesforceClient(SalesforceConfig.from_env()))
    connector.check_org()
    return connector


def test_gawe_chooses_the_attached_version(clm: SalesforceCLM, manifest: dict[str, Any]) -> None:
    chosen = clm.documents.choose(manifest["contract"])
    assert chosen.document_id[:15] == manifest["document_id"][:15]
    assert chosen.version_id[:15] == manifest["version_id"][:15]


def test_gawe_reads_that_version_or_refuses_it_as_expected(
    clm: SalesforceCLM, manifest: dict[str, Any]
) -> None:
    _, source = cr.document_wiring(clm)
    assert source is not None
    expect = manifest["expect"]
    if expect != "accepted":
        with pytest.raises(SourceError) as refused:
            source.fetch("t1", manifest["contract"])
        assert refused.value.code == expect, f"{manifest['case']}: {refused.value.code}"
        return
    ref = source.fetch("t1", manifest["contract"]).ref
    assert ref.system == "salesforce"
    assert ref.document_id[:15] == manifest["document_id"][:15]
    assert ref.version_id[:15] == manifest["version_id"][:15]
    assert ref.sha256 == manifest["sha256"] and ref.byte_size == manifest["byte_size"]
    assert ref.file_type == manifest["file_type"]
    marks = manifest.get("marks", [])
    assert (ref.hidden_chars > 0) == ("hidden" in marks), ref.hidden_chars
    assert ref.tracked_changes == ("tracked_changes" in marks)
