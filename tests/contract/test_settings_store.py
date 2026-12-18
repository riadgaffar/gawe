"""M30 S1: settings versions on both backends: seeded once, numbered, never edited, one active,
activation checks its base, and every state change outside the design's list is refused."""

import uuid
from collections.abc import Callable
from datetime import timedelta

import pytest

from gawe.core.maintenance import InMemoryMaintenanceStore, MaintenanceStore
from gawe.core.settings_versions import (
    InMemorySettingsVersionStore,
    SettingsConflictError,
    SettingsVersion,
    SettingsVersionStore,
    settings_hash,
)
from tests.contract.conftest import ALICE, BOB, TENANT, Backend
from tests.fixtures.fenced import approved_by, fenced_intent
from tests.flow import T0

APP = "contract_review"
V1 = {"large_deal_threshold": 100000}
LATER = T0 + timedelta(hours=1)


@pytest.fixture
def store(backend: Backend) -> SettingsVersionStore:
    if backend.name == "memory":
        return InMemorySettingsVersionStore(jobs=InMemoryMaintenanceStore())
    from gawe.db.settings_store import PostgresSettingsVersionStore

    return PostgresSettingsVersionStore(backend.steps._bind)  # type: ignore[attr-defined]


@pytest.fixture
def activate(store: SettingsVersionStore, backend: Backend) -> Callable[[int], SettingsVersion]:
    """Activates a version as its run's apply does: under a fenced write intent (M39 D6), with
    both people holding and BOB as the approver."""
    jobs: MaintenanceStore
    if isinstance(store, InMemorySettingsVersionStore):
        assert store.jobs is not None
        jobs = store.jobs
    else:
        from gawe.db.maintenance_store import PostgresMaintenanceStore

        jobs = PostgresMaintenanceStore(backend.conn)

    def go(version: int) -> SettingsVersion:
        fence = fenced_intent(
            jobs, tenant_id=TENANT, run_id=backend.run_id, now=LATER, step_id=f"apply-{version}"
        )
        return store.activate(
            TENANT,
            APP,
            version,
            fence=fence,
            clock=lambda: LATER,
            authorize=lambda: approved_by(BOB),
        )

    return go


def propose(store: SettingsVersionStore, threshold: int, base: int = 1) -> int:
    return store.propose(
        TENANT,
        APP,
        {"large_deal_threshold": threshold},
        base_version=base,
        proposed_by=ALICE,
        dry_run={"changed": 0},
        now=T0,
    ).version


def test_seeding_writes_version_one_once(store: SettingsVersionStore) -> None:
    assert store.active(TENANT, APP) is None
    first = store.seed(TENANT, APP, V1, now=T0)
    again = store.seed(TENANT, APP, {"large_deal_threshold": 1}, now=LATER)
    assert first == again
    assert (first.version, first.state, first.settings) == (1, "active", V1)
    assert first.settings_sha256 == settings_hash(V1) and first.base_version is None
    assert [v.version for v in store.history(TENANT, APP)] == [1]


def test_proposals_are_numbered_and_name_their_base(store: SettingsVersionStore) -> None:
    store.seed(TENANT, APP, V1, now=T0)
    assert [propose(store, 250000), propose(store, 300000)] == [2, 3]
    two = store.get(TENANT, APP, 2)
    assert two is not None
    assert (two.state, two.base_version, two.proposed_by) == ("proposed", 1, ALICE)
    assert two.dry_run == {"changed": 0}
    assert [v.version for v in store.history(TENANT, APP)] == [1, 2, 3]
    with pytest.raises(SettingsConflictError) as missing:
        propose(store, 1, base=9)
    assert missing.value.code == "not_found"


def test_activation_retires_the_base_in_the_same_step(
    store: SettingsVersionStore, activate: Callable[[int], SettingsVersion]
) -> None:
    store.seed(TENANT, APP, V1, now=T0)
    propose(store, 250000)
    active = activate(2)
    assert (active.state, active.decided_by, active.settings) == (
        "active",
        BOB,
        {"large_deal_threshold": 250000},
    )
    old = store.get(TENANT, APP, 1)
    assert old is not None and old.state == "retired"
    assert store.active(TENANT, APP) == active
    assert activate(2) == active  # a retried apply


def test_a_second_proposal_on_the_same_base_is_refused_then_superseded(
    store: SettingsVersionStore,
    activate: Callable[[int], SettingsVersion],
) -> None:
    store.seed(TENANT, APP, V1, now=T0)
    propose(store, 250000)
    propose(store, 300000)
    activate(2)
    with pytest.raises(SettingsConflictError) as moved:
        activate(3)
    assert moved.value.code == "base_moved"
    settled = store.settle(TENANT, APP, 3, "superseded", decided_by=None, now=LATER)
    assert settled.state == "superseded"
    active = store.active(TENANT, APP)
    assert active is not None and active.version == 2


def test_a_rejected_proposal_stays_rejected(
    store: SettingsVersionStore, activate: Callable[[int], SettingsVersion]
) -> None:
    store.seed(TENANT, APP, V1, now=T0)
    propose(store, 250000)
    rejected = store.settle(TENANT, APP, 2, "rejected", decided_by=BOB, now=LATER)
    assert (rejected.state, rejected.decided_by) == ("rejected", BOB)
    assert store.settle(TENANT, APP, 2, "rejected", decided_by=BOB, now=LATER) == rejected
    with pytest.raises(SettingsConflictError) as refused:
        activate(2)
    assert refused.value.code == "not_proposed"
    with pytest.raises(SettingsConflictError):
        store.settle(TENANT, APP, 2, "superseded", decided_by=None, now=LATER)
    with pytest.raises(SettingsConflictError):  # the active version is never settled
        store.settle(TENANT, APP, 1, "rejected", decided_by=BOB, now=LATER)


def test_the_applying_run_is_recorded_once(backend: Backend, store: SettingsVersionStore) -> None:
    store.seed(TENANT, APP, V1, now=T0)
    propose(store, 250000)
    recorded = store.record_run(TENANT, APP, 2, backend.run_id)
    assert recorded.run_id == backend.run_id
    assert store.record_run(TENANT, APP, 2, backend.run_id) == recorded
    with pytest.raises(SettingsConflictError):
        store.record_run(TENANT, APP, 2, str(uuid.uuid4()))


def test_versions_belong_to_one_tenant_and_app(store: SettingsVersionStore) -> None:
    store.seed(TENANT, APP, V1, now=T0)
    assert store.active(TENANT, "it_access") is None
    assert store.get(TENANT, "it_access", 1) is None
    assert store.history("00000000-0000-0000-0000-0000000000b9", APP) == []
