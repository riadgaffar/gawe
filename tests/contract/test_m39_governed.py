# ruff: noqa: F811  (the harness fixtures are imported by name)
"""M39 S5 in the temporal harness: governed changes are checked when applied, fenced against
stale workers (design D6; scenarios TA-V8, V9, V10, V15).

`before_invoke` holds a governed apply after D1's check and the dispatch fence, just before the
tool runs, so authority can be removed between the early check and the one at commit, and a
worker can be stalled there while recovery takes its intent over.

Skipped unless GAWE_TEST_DATABASE_URL is set (`make test-integration`).
"""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("jwt")

from sqlalchemy import text  # noqa: E402

from gawe.api.settings_runs import SettingsChanges  # noqa: E402
from gawe.apps import contract_review as cr  # noqa: E402
from gawe.core.maintenance import MaintenanceJob  # noqa: E402
from gawe.core.verification import READBACK_KIND, VerificationResolver  # noqa: E402
from tests.contract.test_temporal_authority import (  # noqa: E402, F401
    app,
    change,
    mail,
    offered,
    points,
    run_status,
    scenario,
    step_status,
    until,
)
from tests.fixtures.temporal.app import TemporalApp  # noqa: E402
from tests.fixtures.temporal.barrier import Barrier  # noqa: E402
from tests.fixtures.temporal.barriers import Points  # noqa: E402
from tests.fixtures.temporal.db import scenario_db  # noqa: E402, F401
from tests.fixtures.temporal.people import Authority, roles  # noqa: E402
from tests.flow import Crash  # noqa: E402

NEW_SETTINGS = {**cr.DEFAULT_SETTINGS, "review_levels_always": ["low", "medium"]}


# -- helpers ---------------------------------------------------------------------------------


def settings_at_apply(
    app: TemporalApp, change: Authority, points: Points
) -> tuple[str, int, Barrier]:
    """A settings change approved by sec, its apply held just before the tool runs."""
    assert app.get("adm", "/v1/settings").status_code == 200  # seeds version 1
    proposed = change.propose_settings(app, "adm", NEW_SETTINGS)
    app.settle()
    (item,) = offered(app, "sec")
    run_id = str(item["run_id"])
    barrier = points.before_invoke("apply", run=run_id)
    assert app.decide("sec", item).status_code == 200
    barrier.wait_reached()
    assert change.settings_version() == 1
    return run_id, proposed, barrier


def people_at_apply(app: TemporalApp, change: Authority, points: Points) -> tuple[str, Barrier]:
    """A people change (nora gains case_manager) approved by sec, its apply held."""
    proposed = change.propose_people(app, "adm", "roles", "nora", add=["case_manager"])
    assert proposed["run"] is not None, proposed
    app.settle()
    (item,) = offered(app, "sec")
    run_id = str(item["run_id"])
    barrier = points.before_invoke("apply", run=run_id)
    assert app.decide("sec", item).status_code == 200
    barrier.wait_reached()
    return run_id, barrier


def intents(app: TemporalApp, run_id: str) -> list[MaintenanceJob]:
    found = app.stores.maintenance.for_run(app.scenario.tenant.id, run_id)
    return sorted(
        (j for j in found if j.kind == READBACK_KIND and j.step_id == "apply"),
        key=lambda j: j.payload.get("generation", 0),
    )


def attempts(app: TemporalApp, run_id: str) -> list[tuple[int, str, bool | None]]:
    return [
        (a.attempt, a.status, a.reached_target)
        for a in app.stores.executions.attempts(run_id, "apply")
    ]


def resolver(app: TemporalApp) -> VerificationResolver:
    return app.service._orch._executor.verification  # type: ignore[no-any-return]


def recover(app: TemporalApp, run_id: str) -> Any:
    """Recovery reads the step's intent back, from outside the stalled worker."""
    return resolver(app).resolve(app.stores.steps.get(run_id, "apply"))


def readbacks(app: TemporalApp, run_id: str) -> int:
    return len(app.scenario.record.entries("readback.observed", run=run_id))


def asked_again_for_settings(app: TemporalApp, run_id: str) -> Any:
    """D4 after a refusal at commit: the approval voided, a fresh request offered to sec2."""
    first, fresh = app.stores.approvals.for_step(run_id, "apply")
    assert (first.decision, first.void_reason) == ("approved", "approver_lost")
    assert fresh.decision is None and fresh.voided_at is None
    current = app.stores.steps.get(run_id, "apply")
    assert str(current.status) == "awaiting_approval" and current.authorization_generation == 1
    (item,) = offered(app, "sec2", run_id)
    return item


@contextmanager
def tenant_locked(app: TemporalApp) -> Iterator[Any]:
    """Holds the tenant lock in an open transaction, as a people change does while it runs."""
    conn = app.scenario.engine.connect()
    try:
        conn.execute(
            text("SELECT people_lock_tenant(CAST(:t AS uuid))"), {"t": app.scenario.tenant.id}
        )
        yield conn
    finally:
        conn.rollback()
        conn.close()


# -- TA-V8: refused at commit, with the right code and next step -----------------------------


def test_v8_a_settings_approver_lost_after_the_early_check_is_refused_at_commit_and_asked_again(
    app: TemporalApp, change: Authority, points: Points
) -> None:
    run_id, proposed, barrier = settings_at_apply(app, change, points)
    change.remove_role("sec", "security_admin")  # after D1 passed, before D6's lock
    barrier.release()
    app.settle()

    assert change.settings_version() == 1
    (refused,) = intents(app, run_id)
    assert refused.result == {"outcome": "not_dispatched", "code": "approver_lost"}
    assert refused.evidence["refusal"]["code"] == "approver_lost"
    assert attempts(app, run_id) == [(1, "failed", False)]
    item = asked_again_for_settings(app, run_id)
    assert app.decide("sec2", item).status_code == 200
    app.settle()
    assert change.settings_version() == proposed
    assert app.stores.settings.get(app.scenario.tenant.id, "contract_review", proposed).decided_by \
        == app.scenario.tenant["sec2"]  # fmt: skip


def test_v8_a_settings_proposer_lost_after_the_early_check_ends_the_run(
    app: TemporalApp, change: Authority, points: Points
) -> None:
    run_id, _, barrier = settings_at_apply(app, change, points)
    change.remove_role("adm", "admin")
    barrier.release()
    app.settle()

    assert change.settings_version() == 1
    (refused,) = intents(app, run_id)
    assert refused.result == {"outcome": "not_dispatched", "code": "proposer_lost"}
    assert (step_status(app, run_id, "apply"), run_status(app, run_id)) == ("failed", "failed")
    assert app.stores.runs.get(run_id).error == "proposer_lost"


@pytest.mark.parametrize(
    ("who", "role", "code"),
    [("adm", "admin", "proposer_lost"), ("sec", "security_admin", "approval_void")],
    ids=["proposer", "approver"],
)
def test_v8_a_people_change_is_refused_at_commit(
    app: TemporalApp, change: Authority, points: Points, who: str, role: str, code: str
) -> None:
    run_id, barrier = people_at_apply(app, change, points)
    change.remove_role(who, role)
    barrier.release()
    app.settle()

    assert "case_manager" not in roles(app.scenario.engine, app.scenario.tenant["nora"])
    (refused,) = intents(app, run_id)
    assert refused.result == {"outcome": "not_dispatched", "code": code}
    current = app.stores.steps.get(run_id, "apply")
    assert (str(current.status), current.error, current.authorization_generation) == (
        "failed",
        code,
        0,
    )  # a people change has no second approval: terminal either way
    assert run_status(app, run_id) == "failed"


# -- TA-V9: refused, then a crash before the result is recorded ------------------------------


@pytest.mark.parametrize("second_crash", [False, True], ids=["one crash", "crash after proof"])
def test_v9_a_refusal_lost_in_a_crash_is_proven_not_applied_and_recorded_once(
    app: TemporalApp,
    change: Authority,
    points: Points,
    monkeypatch: pytest.MonkeyPatch,
    second_crash: bool,
) -> None:
    run_id, proposed, barrier = settings_at_apply(app, change, points)
    change.remove_role("sec", "security_admin")
    with monkeypatch.context() as m:

        def dies(*_: Any, **__: Any) -> Any:
            raise Crash("the process died after the rollback, before recording the refusal")

        m.setattr(VerificationResolver, "refuse", dies)
        barrier.release()
        until(lambda: not app.runner.alive, "the worker to die")
    (open_intent,) = intents(app, run_id)
    assert open_intent.result is None and attempts(app, run_id) == [(1, "started", None)]

    after = app.restart()
    try:
        after.settle()
        app.scenario.clock.advance(seconds=31)  # the dead worker's lease runs out
        if second_crash:
            with monkeypatch.context() as m:

                def dies_after_proof(*_: Any, **__: Any) -> Any:
                    raise Crash("the process died after the proof, before the result")

                m.setattr(VerificationResolver, "_finish_not_applied", dies_after_proof)
                with pytest.raises(Crash):
                    recover(after, run_id)
            (proven,) = intents(after, run_id)
            assert "not_applied" in proven.evidence and proven.result is None
            assert readbacks(after, run_id) == 1
            app.scenario.clock.advance(seconds=31)  # the crashed recovery's lease runs out
        recover(after, run_id)
        after.service._orch.advance(run_id)
        after.settle()

        (settled,) = [j for j in intents(after, run_id) if not j.payload.get("generation")]
        assert settled.result == {"outcome": "not_dispatched", "code": "approver_lost"}
        assert settled.evidence["not_applied"]["observed"]["applied"] is False
        assert "refusal" not in settled.evidence  # never recorded by the dead worker
        assert readbacks(after, run_id) == 1  # the proof is read once, never again
        assert attempts(after, run_id)[0] == (1, "failed", False)
        assert change.settings_version() == 1
        item = asked_again_for_settings(after, run_id)
        assert after.decide("sec2", item).status_code == 200
        after.settle()
        assert change.settings_version() == proposed
    finally:
        after.close()


def test_v9_an_activation_committed_before_a_crash_is_recovered_as_applied(
    app: TemporalApp, change: Authority, points: Points, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review of S5: the activation commits, then the worker dies before recording its
    output. Recovery reads the version back as active and completes the run with the output
    rebuilt from the target, as the people adapter does, never `output_schema_invalid`."""
    run_id, proposed, barrier = settings_at_apply(app, change, points)
    store = app.service._settings.store  # type: ignore[union-attr]
    with monkeypatch.context() as m:
        activate = store.activate

        def commits_then_dies(*args: Any, **kwargs: Any) -> Any:
            activate(*args, **kwargs)
            raise Crash("the process died after the activation committed")

        m.setattr(store, "activate", commits_then_dies)
        barrier.release()
        until(lambda: not app.runner.alive, "the worker to die")
    assert change.settings_version() == proposed
    assert app.stores.executions.load_output(run_id, "apply") is None

    after = app.restart()
    try:
        after.settle()
        app.scenario.clock.advance(seconds=31)  # the dead worker's lease runs out
        recover(after, run_id)
        after.service._orch.advance(run_id)
        after.settle()
        run = after.stores.runs.get(run_id)
        assert (run.status.value, run.error) == ("completed", None)
        step = after.stores.steps.get(run_id, "apply")
        assert (step.status.value, step.error) == ("succeeded", None)
        output = after.stores.executions.load_output(run_id, "apply")
        assert output is not None and output["version"] == proposed
        assert output["state"] == "active"
        assert change.settings_version() == proposed
        (intent,) = intents(after, run_id)
        assert intent.result is not None
        assert (intent.result["outcome"], intent.result["code"]) == ("agreement", "readback_agreed")
    finally:
        after.close()


# -- TA-V10: a role removal racing an activation ---------------------------------------------


def test_v10_an_activation_holding_the_lock_commits_before_the_removal_applies(
    app: TemporalApp, change: Authority, points: Points, monkeypatch: pytest.MonkeyPatch
) -> None:
    inside, go = threading.Event(), threading.Event()
    original = SettingsChanges._authorize

    def held(self: SettingsChanges, call: Any) -> Any:
        inside.set()  # the activation holds the tenant lock and the intent's
        assert go.wait(10)
        return original(self, call)

    monkeypatch.setattr(SettingsChanges, "_authorize", held)
    run_id, proposed, barrier = settings_at_apply(app, change, points)
    barrier.release()
    assert inside.wait(10)
    removal = threading.Thread(target=change.remove_role, args=("sec", "security_admin"))
    removal.start()
    time.sleep(0.3)
    assert removal.is_alive()  # the removal waits for the activation's tenant lock
    go.set()
    removal.join(10)
    app.settle()
    assert change.settings_version() == proposed
    assert "security_admin" not in roles(app.scenario.engine, app.scenario.tenant["sec"])
    activated = app.stores.settings.get(app.scenario.tenant.id, "contract_review", proposed)
    assert activated is not None and activated.decided_by == app.scenario.tenant["sec"]


def test_v10_a_removal_holding_the_lock_makes_the_activation_ask_again(
    app: TemporalApp, change: Authority, points: Points
) -> None:
    run_id, proposed, barrier = settings_at_apply(app, change, points)
    with tenant_locked(app) as conn:
        conn.execute(
            text(
                "DELETE FROM user_roles ur USING roles r WHERE ur.user_id = CAST(:u AS uuid) "
                "AND r.id = ur.role_id AND r.name = 'security_admin'"
            ),
            {"u": app.scenario.tenant["sec"]},
        )
        barrier.release()
        time.sleep(0.3)
        assert change.settings_version() == 1  # the activation waits for the lock
        conn.commit()  # the removal commits; the activation then reads sec without the role
    app.settle()
    assert change.settings_version() == 1  # never committed with an approver who'd lost it
    (refused,) = intents(app, run_id)
    assert refused.result == {"outcome": "not_dispatched", "code": "approver_lost"}
    asked_again_for_settings(app, run_id)


# -- TA-V15: a stalled worker can't apply after recovery took over ---------------------------


def test_v15_a_stalled_worker_resumes_after_a_takeover_and_its_apply_is_fenced(
    app: TemporalApp, change: Authority, points: Points
) -> None:
    run_id, _, barrier = settings_at_apply(app, change, points)
    app.scenario.clock.advance(seconds=31)  # the worker's lease runs out while it's stalled
    recover(app, run_id)  # takes the intent over, reads `not_applied`, both people hold
    (settled,) = intents(app, run_id)
    assert settled.result == {"outcome": "not_dispatched", "code": "governed_not_applied"}
    assert attempts(app, run_id) == [(1, "failed", False)]

    barrier.release()  # the stalled worker resumes and applies
    app.settle()
    assert change.settings_version() == 1  # its apply failed the fence: nothing applied
    (after,) = intents(app, run_id)  # it overwrote nothing: result, evidence, attempt, step
    assert (after.result, after.evidence) == (settled.result, settled.evidence)
    assert attempts(app, run_id) == [(1, "failed", False)]
    current = app.stores.steps.get(run_id, "apply")
    assert (str(current.status), current.error) == ("failed", "governed_not_applied")


def test_v15_recovery_wins_while_the_stalled_worker_would_record_a_refusal(
    app: TemporalApp, change: Authority, points: Points, monkeypatch: pytest.MonkeyPatch
) -> None:
    inside, go = threading.Event(), threading.Event()
    original = VerificationResolver.refuse

    def stalled(self: VerificationResolver, *a: Any, **kw: Any) -> Any:
        inside.set()  # the apply refused and rolled back; the worker is about to record it
        assert go.wait(10)
        return original(self, *a, **kw)

    monkeypatch.setattr(VerificationResolver, "refuse", stalled)
    run_id, _, barrier = settings_at_apply(app, change, points)
    change.remove_role("sec", "security_admin")
    barrier.release()
    assert inside.wait(10)
    app.scenario.clock.advance(seconds=31)
    recover(app, run_id)  # takes over; proves not applied; approver_lost asks again
    (settled,) = intents(app, run_id)
    assert settled.result == {"outcome": "not_dispatched", "code": "approver_lost"}
    go.set()
    app.settle()
    (after,) = [j for j in intents(app, run_id) if not j.payload.get("generation")]
    assert (after.result, after.evidence) == (settled.result, settled.evidence)
    assert "refusal" not in after.evidence  # the worker's refusal was never written
    voided = [a for a in app.stores.approvals.for_step(run_id, "apply") if a.voided_at]
    assert len(voided) == 1


def test_v15_a_worker_waiting_on_the_lock_past_its_lease_and_deadline_is_fenced(
    app: TemporalApp, change: Authority, points: Points
) -> None:
    run_id, _, barrier = settings_at_apply(app, change, points)
    with tenant_locked(app):
        barrier.release()
        time.sleep(0.3)  # the worker waits on the tenant lock
        app.scenario.clock.advance(minutes=6)  # past its lease and its deadline
    app.settle()  # the fence reads the time after the locks: dispatch_fenced, nothing recorded
    assert change.settings_version() == 1
    (unsettled,) = intents(app, run_id)
    assert unsettled.result is None and attempts(app, run_id) == [(1, "started", None)]

    recover(app, run_id)  # recovery reads under the lock, even past the deadline
    (settled,) = intents(app, run_id)
    assert settled.result == {"outcome": "not_dispatched", "code": "governed_not_applied"}
    assert attempts(app, run_id) == [(1, "failed", False)]


def test_v15_immediate_removals_and_disables_still_apply_with_no_run_or_fence(
    app: TemporalApp, change: Authority
) -> None:
    removed = change.propose_people(app, "adm", "roles", "lou", remove=["legal_reviewer"])
    assert removed["run"] is None and removed["change"]["state"] == "applied", removed
    disabled = change.propose_people(app, "adm", "disable", "fin")
    assert disabled["run"] is None and disabled["change"]["state"] == "applied", disabled
    assert "legal_reviewer" not in roles(app.scenario.engine, app.scenario.tenant["lou"])
