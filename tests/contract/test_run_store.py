"""The same RunStore tests against the in-memory and Postgres implementations."""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from gawe.core.models import Plan, PlanStep, PolicyDecision
from gawe.core.runs import InMemoryRunStore, RunNotFoundError, RunRecord, RunStore, StaleRunError
from gawe.core.statemachine import IllegalTransitionError, RunStatus
from tests.contract.conftest import ALICE, BOB, TENANT
from tests.helpers import GOLDEN_V1, signer

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
PLAN = Plan(
    steps=(
        PlanStep(id="a", tool="contracts.extract_risks", args={"document_id": "d"}),
        PlanStep(
            id="b",
            tool="crm.write_assessment",
            args={"k": {"$ref": "a.output.x"}},
            depends_on=("a",),
        ),
    )
)


def make_run(**kw: object) -> RunRecord:
    base: dict[str, object] = {
        "run_id": str(uuid.uuid4()),
        "tenant_id": TENANT,
        "acting_user_id": ALICE,
        "roles": ("case_manager", "x"),
        "objective": "do it",
        "profile": "contract_review",
        "created_at": T0,
    }
    return RunRecord(**{**base, **kw})  # type: ignore[arg-type]


@pytest.fixture(params=["memory", "postgres"])
def store(request: pytest.FixtureRequest) -> Iterator[RunStore]:
    if request.param == "memory":
        yield InMemoryRunStore()
        return
    engine = request.getfixturevalue("pg_engine")  # skips when Postgres is not configured
    from gawe.db.run_store import PostgresRunStore

    conn = engine.connect()
    try:
        yield PostgresRunStore(conn)
    finally:
        conn.rollback()
        conn.close()


def decision() -> object:
    from tests.flow import Flow

    return Flow().judge("contracts.send_email", {"to": "x@partner.com", "body": "b"})


def test_add_and_get_round_trip(store: RunStore) -> None:
    run = make_run(document="some text")
    store.add(run)
    got = store.get(run.run_id)
    assert got == run
    assert got.status is RunStatus.CREATED and got.plan is None and got.plan_version == 0


def test_a_runs_document_reference_round_trips_and_survives_updates(store: RunStore) -> None:
    from gawe.core.sources import DocumentRef

    ref = DocumentRef(
        system="salesforce",
        document_id="069000000000001",
        version_id="068000000000001",
        sha256="ab" * 32,
        byte_size=48_211,
        file_type="pdf",
        pages=4,
        hidden_chars=12,
        hidden_exact=False,
        tracked_changes=True,
    )
    run = make_run(document="contract text", source_id="C-1004", document_ref=ref)
    store.add(run)
    assert store.get(run.run_id).document_ref == ref
    store.transition(run.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING)
    store.update(run.run_id, document=None)
    assert store.get(run.run_id).document_ref == ref
    assert store.get(make_run_added(store).run_id).document_ref is None


def make_run_added(store: RunStore) -> RunRecord:
    run = make_run()
    store.add(run)
    return run


def test_a_runs_source_id_round_trips_and_survives_updates(store: RunStore) -> None:
    run = make_run(profile="it_access", document="ticket body", source_id="AR-2041")
    store.add(run)
    assert store.get(run.run_id).source_id == "AR-2041"
    store.transition(run.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING)
    store.update(run.run_id, document=None)
    assert store.get(run.run_id).source_id == "AR-2041"
    assert store.get(run.run_id).document is None
    plain = make_run()
    store.add(plain)
    assert store.get(plain.run_id).source_id is None


def test_a_runs_model_mode_round_trips_and_survives_updates(store: RunStore) -> None:
    """M29: a scripted demo run keeps its mode; any other run has none."""
    run = make_run(document="contract", model_mode="fooled")
    store.add(run)
    store.transition(run.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING)
    store.update(run.run_id, document=None)
    assert store.get(run.run_id).model_mode == "fooled"
    plain = make_run()
    store.add(plain)
    assert store.get(plain.run_id).model_mode is None


def test_duplicate_and_unknown(store: RunStore) -> None:
    run = make_run()
    store.add(run)
    with pytest.raises(ValueError):
        store.add(run)
    with pytest.raises(RunNotFoundError):
        store.get(str(uuid.uuid4()))
    with pytest.raises(RunNotFoundError):
        store.update(str(uuid.uuid4()), error="x")


def test_transition_is_compare_and_set_and_checks_the_table(store: RunStore) -> None:
    run = make_run()
    store.add(run)
    moved = store.transition(run.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING)
    assert moved.status is RunStatus.PLANNING
    with pytest.raises(StaleRunError):
        store.transition(run.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING)
    with pytest.raises(IllegalTransitionError):
        store.transition(run.run_id, expected=RunStatus.PLANNING, to=RunStatus.COMPLETED)
    assert store.get(run.run_id).status is RunStatus.PLANNING


def test_plan_findings_and_decisions_survive_a_reload(store: RunStore) -> None:
    run = make_run(document="text")
    store.add(run)
    store.transition(run.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING)
    store.update(run.run_id, findings={"risk": "high"}, findings_schema_id="s1", document=None)
    store.update(run.run_id, plan=PLAN, plan_version=1, planner_model="m-1")
    d = decision()
    # A decision recorded before M16b (format 1) next to a current one (format 2, with checks).
    old = PolicyDecision.model_validate_json(GOLDEN_V1[0])
    store.update(run.run_id, decisions={"b": d, "a": old})
    got = store.get(run.run_id)
    assert got.plan == PLAN and got.plan_version == 1 and got.planner_model == "m-1"
    assert got.findings == {"risk": "high"} and got.findings_schema_id == "s1"
    assert got.document is None
    assert got.decisions == {"b": d, "a": old}
    assert got.decisions["b"].format == 2 and got.decisions["b"].checks
    assert got.decisions["a"].format == 1
    # the stored decisions are still validly signed
    assert signer().verify(got.decisions["b"]) and signer().verify(got.decisions["a"])


def test_new_plan_needs_a_higher_version(store: RunStore) -> None:
    run = make_run()
    store.add(run)
    store.transition(run.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING)
    store.update(run.run_id, plan=PLAN, plan_version=1, planner_model="m")
    with pytest.raises((ValueError, StaleRunError)):
        store.update(run.run_id, plan=PLAN, plan_version=1, planner_model="m")
    store.update(run.run_id, plan=PLAN, plan_version=2, planner_model="m2")
    assert store.get(run.run_id).plan_version == 2


def test_update_cannot_touch_protected_fields(store: RunStore) -> None:
    run = make_run()
    store.add(run)
    for field in ("status", "tenant_id", "acting_user_id", "roles", "objective"):
        with pytest.raises(ValueError):
            store.update(run.run_id, **{field: "x"})


def test_list_for_tenant_is_newest_first_and_scoped(store: RunStore) -> None:
    older = make_run(created_at=T0)
    newer = make_run(created_at=T0 + timedelta(hours=1))
    store.add(older)
    store.add(newer)
    ids = [r.run_id for r in store.list_for_tenant(TENANT)]
    assert ids.index(newer.run_id) < ids.index(older.run_id)
    assert store.list_for_tenant("00000000-0000-0000-0000-0000000000ff") == []
    assert len(store.list_for_tenant(TENANT, limit=1)) == 1


def test_list_for_tenant_by_starter_filters_before_the_limit(store: RunStore) -> None:
    # M32: a service's list. Bob's run is the oldest; newer runs by Alice come first otherwise.
    bobs = make_run(acting_user_id=BOB, created_at=T0 - timedelta(days=1))
    store.add(bobs)
    for hours in range(3):
        store.add(make_run(created_at=T0 + timedelta(hours=hours)))
    assert [r.run_id for r in store.list_for_tenant(TENANT, limit=1, acting_user_id=BOB)] == [
        bobs.run_id
    ]
    mine = store.list_for_tenant(TENANT, limit=100, acting_user_id=ALICE)
    assert mine and all(r.acting_user_id == ALICE for r in mine)


def test_list_by_status_spans_tenants_oldest_first(store: RunStore) -> None:
    old = make_run(created_at=T0)
    new = make_run(created_at=T0 + timedelta(hours=1))
    done = make_run(created_at=T0 + timedelta(hours=2))
    for run in (new, old, done):
        store.add(run)
    store.transition(done.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING)
    store.transition(done.run_id, expected=RunStatus.PLANNING, to=RunStatus.FAILED)
    found = [r.run_id for r in store.list_by_status([RunStatus.CREATED, RunStatus.PLANNING])]
    assert found.index(old.run_id) < found.index(new.run_id)
    assert done.run_id not in found
    assert store.list_by_status([]) == []
    assert len(store.list_by_status([RunStatus.CREATED], limit=1)) == 1


def test_finishing_clears_nothing_the_caller_did_not_ask_for(store: RunStore) -> None:
    run = make_run()
    store.add(run)
    store.transition(run.run_id, expected=RunStatus.CREATED, to=RunStatus.PLANNING)
    done = store.transition(
        run.run_id,
        expected=RunStatus.PLANNING,
        to=RunStatus.FAILED,
        error="planning_failed",
        completed_at=T0 + timedelta(minutes=1),
        document=None,
    )
    got = store.get(run.run_id)
    assert got == done and got.error == "planning_failed"
    assert BOB != ALICE  # fixtures sanity


@pytest.mark.parametrize("version", [None, "1.0.0"])
def test_trusted_pin_and_legacy_plan_shape_survive_storage(
    store: RunStore, version: str | None
) -> None:
    raw = {"id": "restore", "tool": "crm.restore_assessment", "args": {}, "depends_on": []}
    if version is not None:
        raw["tool_version"] = version
    plan = Plan.model_validate({"steps": [raw]})
    run = make_run(profile="undo")
    store.add(run)
    store.update(run.run_id, plan=plan, plan_version=1)
    loaded = store.get(run.run_id).plan
    assert loaded is not None
    assert loaded.model_dump(mode="json") == {"steps": [raw]}
    assert loaded.steps[0].tool_version == version
