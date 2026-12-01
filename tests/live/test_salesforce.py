"""M31 S3: the connector against a real Salesforce org (`make test-live`).

These run only with `GAWE_LIVE=1` and `GAWE_SF_*` set; `make check` never runs them. They need
the org from docs/salesforce.md: GAWE's metadata deployed, the contracts seeded, the integration
user and app set up. They write ratings to C-1004 only, a contract no demo scene uses, through
GAWE's endpoint, and put its rating back afterwards. Every write uses a fresh key.
"""

import os
import threading
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from gawe.connectors.base import ConnectorError
from gawe.connectors.salesforce import SalesforceClient, SalesforceCLM, SalesforceConfig
from gawe.connectors.salesforce.client import SalesforceUnavailable
from gawe.connectors.salesforce.faults import FaultTransport

pytestmark = pytest.mark.skipif(
    os.environ.get("GAWE_LIVE") != "1" or not SalesforceConfig.configured(),
    reason="live Salesforce tests: run `make test-live` with GAWE_SF_* in .env",
)
CONTRACT = "C-1004"


def key() -> str:
    return uuid.uuid4().hex + uuid.uuid4().hex  # 64 characters, never reused


@pytest.fixture(scope="module")
def faults() -> FaultTransport:
    return FaultTransport()


@pytest.fixture(scope="module")
def clm(faults: FaultTransport) -> Iterator[SalesforceCLM]:
    connector = SalesforceCLM(SalesforceClient(SalesforceConfig.from_env(), transport=faults))
    connector.check_org()  # never production
    before, _ = connector.current_assessment(CONTRACT)
    yield connector
    # Put C-1004's rating back as it was, through the endpoint, so the org is left as found.
    after, revision = connector.current_assessment(CONTRACT)
    if after != before:
        connector.restore_assessment(key(), CONTRACT, before, contract_version=revision)


def rate(clm: SalesforceCLM, level: str, k: str | None = None, version: str | None = None) -> Any:
    bound = version or clm.contract_version(CONTRACT)
    return clm.set_assessment(
        k or key(), CONTRACT, level, f"live test {level}", contract_version=bound
    )


def test_the_org_is_a_developer_edition(clm: SalesforceCLM) -> None:
    assert clm.check_org() == "Developer Edition"


def test_contracts_read_as_seeded(clm: SalesforceCLM) -> None:
    contract = clm.get_contract("C-1001")
    assert contract["deal_value"] == 45000 and contract["counterparty"] == "Northwind Logistics Ltd"
    assert "risk_level" not in contract
    assert set(clm.deal_values()) >= {"C-1001", "C-1002", "C-1003", "C-1004"}
    with pytest.raises(ConnectorError, match="contract_not_found"):
        clm.get_contract("C-9999")


def test_a_rating_is_written_once_per_key_and_read_back(clm: SalesforceCLM) -> None:
    k, start = key(), int(clm.contract_version(CONTRACT))
    first = rate(clm, "medium", k)
    again = rate(clm, "medium", k, version=str(start))  # the same request, retried
    assert again == first and first["risk_level"] == "medium"
    assessment, revision = clm.current_assessment(CONTRACT)
    assert assessment == {"risk_level": "medium", "summary": "live test medium"}
    assert int(revision) == start + 1  # moved once, not twice
    read = clm.operations.read(k, now=None)  # type: ignore[arg-type]
    assert read is not None and read["operation_key"] == k
    assert (read["record"], read["result_version"]) == ({"contract_version": str(start)}, revision)


def test_a_moved_revision_is_refused_even_when_the_rating_came_back(clm: SalesforceCLM) -> None:
    start = clm.contract_version(CONTRACT)
    rate(clm, "high")
    rate(clm, "medium")  # away and (possibly) back: the revision moved twice
    k = key()
    with pytest.raises(ConnectorError) as refused:
        rate(clm, "low", k, version=start)
    assert refused.value.code == "record_changed"
    assert clm.operations.read(k, now=None) is None  # type: ignore[arg-type]
    assert clm.current_assessment(CONTRACT)[0]["risk_level"] == "medium"  # type: ignore[index]


def test_a_restore_works_at_the_revision_the_write_left_and_only_then(clm: SalesforceCLM) -> None:
    prior, _ = clm.current_assessment(CONTRACT)
    rate(clm, "low")
    left = clm.contract_version(CONTRACT)
    reply = clm.restore_assessment(key(), CONTRACT, prior, contract_version=left)
    assert reply["contract_id"] == CONTRACT
    assert clm.current_assessment(CONTRACT)[0] == prior
    with pytest.raises(ConnectorError, match="record_changed"):
        clm.restore_assessment(key(), CONTRACT, prior, contract_version=left)


def test_a_dropped_reply_is_settled_by_reading_back(
    clm: SalesforceCLM, faults: FaultTransport
) -> None:
    k, start = key(), int(clm.contract_version(CONTRACT))
    faults.drop_reply_after_write = True
    with pytest.raises(SalesforceUnavailable):
        rate(clm, "high", k)
    read = clm.operations.read(k, now=None)  # type: ignore[arg-type]
    assert read is not None and read["risk_level"] == "high"  # Salesforce applied it
    assert rate(clm, "high", k, version=str(start)) == {  # a retry finds it, writes nothing
        "assessment_id": read["assessment_id"],
        "contract_id": CONTRACT,
        "risk_level": "high",
    }
    assert int(clm.contract_version(CONTRACT)) == start + 1


def test_a_timeout_before_sending_writes_nothing(
    clm: SalesforceCLM, faults: FaultTransport
) -> None:
    k, start = key(), clm.contract_version(CONTRACT)
    faults.timeout_before_write = True
    with pytest.raises(SalesforceUnavailable):
        rate(clm, "low", k)
    assert clm.operations.read(k, now=None) is None  # type: ignore[arg-type]
    assert clm.contract_version(CONTRACT) == start


def test_two_requests_with_one_key_at_once_write_once(clm: SalesforceCLM) -> None:
    k, start = key(), clm.contract_version(CONTRACT)
    replies: list[Any] = []
    errors: list[BaseException] = []

    def send() -> None:
        try:
            replies.append(rate(clm, "medium", k, version=start))
        except BaseException as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=send) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Either both got the one operation, or the loser was refused because the winner moved the
    # revision first; never two operations or two revision moves.
    assert len(replies) + len(errors) == 2 and replies
    assert all(r == replies[0] for r in replies)
    assert all(isinstance(e, ConnectorError) and e.code == "record_changed" for e in errors)
    assert int(clm.contract_version(CONTRACT)) == int(start) + 1
