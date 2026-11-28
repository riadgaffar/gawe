"""M30 S2: a settings change on durable Postgres stores: proposed, approved by a security approver,
applied by compare-and-set, read back, settled; a second proposal on the same base superseded; a
rejected one rejected; and a restart reading the stored version, not the file."""

from pathlib import Path
from typing import Any

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.wiring import assemble, postgres_stores
from gawe.apps import contract_review as cr
from gawe.core.audit import verify_chain
from gawe.llm.fake import FakeProvider
from tests.contract.conftest import ALICE, BOB, TENANT
from tests.helpers import signer

APP = "contract_review"
ADMIN = Identity(TENANT, ALICE, frozenset({"admin"}))
SECURITY = Identity(TENANT, BOB, frozenset({"security_admin"}))


def test_postgres_settings_change_lifecycle(pg_engine: Any, tmp_path: Path) -> None:
    stores = postgres_stores(pg_engine)

    def start() -> Any:
        return assemble(
            cr.bundle(tmp_path),
            stores=stores,
            signer=signer(),
            provider=FakeProvider([]),
            background=InlineBackground(),
        )

    def approve(service: Any, run_id: str, decision: str = "approved") -> Any:
        (item,) = [i for i in service.inbox(SECURITY) if i.run_id == run_id]
        service.decide(SECURITY, item.approval_id, decision=decision, action_hash=item.action_hash)
        return service.get_run(ADMIN, run_id)

    service = start()
    values = {**dict(cr.DEFAULT_SETTINGS), "large_deal_threshold": 250000}
    first, run = service.propose_settings(ADMIN, values)
    second, other = service.propose_settings(ADMIN, {**values, "large_deal_threshold": 300000})
    assert (first.version, second.version, run.status) == (2, 3, "paused_for_approval")

    done = approve(service, run.run_id)
    assert done.status == "completed"
    active = stores.settings.active(TENANT, APP)
    assert active is not None and (active.version, active.decided_by) == (2, BOB)
    assert active.run_id == run.run_id
    (evidence,) = service.verification_evidence(ADMIN, run.run_id)
    assert evidence.outcome == "agreement"

    lost = approve(service, other.run_id)
    assert lost.status == "failed" and lost.steps[0].error == "record_changed"
    three = stores.settings.get(TENANT, APP, 3)
    assert three is not None and three.state == "superseded"

    third, rejected = service.propose_settings(ADMIN, {**values, "large_deal_threshold": 1})
    approve(service, rejected.run_id, "rejected")
    four = stores.settings.get(TENANT, APP, third.version)
    assert four is not None and four.state == "rejected" and four.decided_by == BOB

    # A restart keeps the approved version, whatever the file says.
    restarted = start()
    assert restarted._settings is not None
    assert restarted._settings.settings.for_tenant(TENANT)["large_deal_threshold"] == 250000
    for run_id in (run.run_id, other.run_id, rejected.run_id):
        assert verify_chain(stores.audit.events(run_id)).ok
