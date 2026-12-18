"""M38 S2: barriers, the causal record and the target hooks in real runs (plan S2).

Every scenario here is instrumented: the step and run stores, the app's tools and read-backs, the
engine's own settings and people tools, and the mock targets write the causal record from inside
the server. Each barrier holds at its boundary with the persisted state the design says; the
cancel handshake records `stop.arrived` while the cancel still waits for the run lock.

These check the harness, not GAWE's authority behaviour: S3 to S5 pin that.

Skipped unless GAWE_TEST_DATABASE_URL is set (`make test-integration`).
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("jwt")

from gawe.apps import contract_review as cr  # noqa: E402
from gawe.connectors.base import TransientConnectorError  # noqa: E402
from gawe.connectors.mock_mail_server import MockMailServer  # noqa: E402
from tests.fixtures.temporal import evidence, oracle, plans  # noqa: E402
from tests.fixtures.temporal.app import Scenario, TemporalApp  # noqa: E402
from tests.fixtures.temporal.barriers import Points, approve_and_hold, release_held  # noqa: E402
from tests.fixtures.temporal.cancel import send_cancel  # noqa: E402
from tests.fixtures.temporal.db import scenario_db  # noqa: E402, F401
from tests.fixtures.temporal.mail import Mail  # noqa: E402
from tests.fixtures.temporal.people import Authority, seed  # noqa: E402


@pytest.fixture
def mail() -> Mail:
    return Mail()


@pytest.fixture
def scenario(
    scenario_db: Any,  # noqa: F811
    tmp_path: Path,
    mail: Mail,
    request: pytest.FixtureRequest,
) -> Iterator[Scenario]:
    s = Scenario(
        engine=scenario_db, tenant=seed(scenario_db), data_dir=tmp_path, make_bundle=mail.bundle
    )
    yield s
    evidence.keep_on_failure(request, s)  # before the schema is dropped


@pytest.fixture
def points(scenario: Scenario, monkeypatch: pytest.MonkeyPatch) -> Points:
    return scenario.instrumented(monkeypatch)


@pytest.fixture
def app(scenario: Scenario, points: Points) -> Iterator[TemporalApp]:
    a = TemporalApp(scenario, [])
    a.sign_in_all()
    yield a
    a.close()


def start(app: TemporalApp, script: plans.Script) -> str:
    app.model.add(script.model)
    return app.start_run("rita", script.document)


def status(app: TemporalApp, run_id: str, step: str) -> str:
    return str(app.stores.steps.get(run_id, step).status)


def attempts(app: TemporalApp, run_id: str, step: str) -> list[tuple[int, str]]:
    return [(a.attempt, str(a.status)) for a in app.stores.executions.attempts(run_id, step)]


def waiting_for_legal(
    app: TemporalApp, script: plans.Script = plans.SINGLE_APPROVED
) -> tuple[str, Any]:
    run_id = start(app, script)
    app.settle()
    assert app.run("rita", run_id)["status"] == "paused_for_approval"
    (item,) = [i for i in app.inbox("lee") if i["run_id"] == run_id]
    return run_id, item


def kinds(app: TemporalApp, run_id: str) -> list[tuple[str, str | None]]:
    return [
        (e.kind, e.data.get("step"))
        for e in app.scenario.record.entries()
        if e.data.get("run") == run_id
    ]


# -- the record from a whole run -----------------------------------------------------------


def test_an_approved_email_writes_the_whole_sequence_in_order(app: TemporalApp, mail: Mail) -> None:
    run_id, item = waiting_for_legal(app)
    assert app.decide("lee", item).status_code == 200
    app.settle()
    assert app.run("rita", run_id)["status"] == "completed"
    # M39 S6: each admission (the step, its approval request, its attempt) is recorded too.
    assert kinds(app, run_id) == [
        ("decision.started", "mail"),
        ("admitted", "mail"),
        ("decision.made", "mail"),
        ("admitted", "mail"),
        ("step.claimed", "mail"),
        ("admitted", "mail"),
        ("target.invoked", "mail"),
        ("target.accepted", "mail"),
        ("readback.observed", "mail"),
    ]
    assert [e.data["admitted"] for e in app.scenario.record.entries("admitted", run=run_id)] == [
        "step",
        "approval",
        "attempt",
    ]
    (accepted,) = oracle.accepted(app.scenario.record, run=run_id)
    assert accepted.data["source"] == "mail_server"
    assert mail.accepted() == [accepted.data["target_key"]]  # backed by the server's own record
    (made,) = app.scenario.record.entries("decision.made", run=run_id)
    assert made.data["outcome"] == "needs_approval"


def test_a_send_that_raises_before_the_mail_server_writes_no_acceptance(
    app: TemporalApp, mail: Mail
) -> None:
    run_id, item = waiting_for_legal(app)
    assert mail.email is not None
    mail.email.faults.fail_next(1)  # MockEmail's own pre-dispatch fault, before submit
    assert app.decide("lee", item).status_code == 200
    app.settle()
    record = app.scenario.record
    invoked = oracle.invoked(record, run=run_id)
    assert [e.data["attempt"] for e in invoked] == [1, 2]
    (accepted,) = oracle.accepted(record, run=run_id)
    assert accepted.seq > invoked[1].seq  # only attempt 2 was accepted
    assert len(mail.accepted()) == 1


def test_a_send_that_raises_inside_the_mail_server_writes_no_acceptance(
    app: TemporalApp, mail: Mail, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, item = waiting_for_legal(app)
    real, failed = MockMailServer._accept, list[int]()

    def once(self: MockMailServer, *a: Any, **kw: Any) -> Any:
        if not failed:
            failed.append(1)
            raise TransientConnectorError("inside_submit")  # rolled back with the transaction
        return real(self, *a, **kw)

    monkeypatch.setattr(MockMailServer, "_accept", once)
    assert app.decide("lee", item).status_code == 200
    app.settle()
    record = app.scenario.record
    invoked = oracle.invoked(record, run=run_id)
    assert len(invoked) == 2 and failed == [1]
    (accepted,) = oracle.accepted(record, run=run_id)
    assert accepted.seq > invoked[1].seq
    assert len(mail.accepted()) == 1


def test_a_settings_activation_is_invoked_accepted_and_read_back(app: TemporalApp) -> None:
    s = app.scenario
    change = Authority(s.engine, s.tenant, s.record)
    assert app.get("adm", "/v1/settings").status_code == 200
    version = change.propose_settings(
        app, "adm", {**cr.DEFAULT_SETTINGS, "review_levels_always": ["low", "medium"]}
    )
    app.settle()
    (item,) = app.inbox("sec")
    assert app.decide("sec", item).status_code == 200
    app.settle()
    assert change.settings_version() == version
    run_id = item["run_id"]
    assert [k for k in kinds(app, run_id) if k[0].startswith(("target", "readback"))] == [
        ("target.invoked", "apply"),
        ("target.accepted", "apply"),
        ("readback.observed", "apply"),
    ]
    (accepted,) = oracle.accepted(s.record, run=run_id)
    assert accepted.data["source"] == "database"
    (read,) = s.record.entries("readback.observed", run=run_id)
    assert read.data["result"] == "agreement"


def test_an_approved_people_change_is_invoked_accepted_and_read_back(app: TemporalApp) -> None:
    s = app.scenario
    proposed = Authority(s.engine, s.tenant, s.record).propose_people(
        app, "adm", "roles", "nora", add=["case_manager"]
    )
    assert proposed["run"] is not None, proposed  # an added role waits for approval
    app.settle()
    (item,) = app.inbox("sec")
    assert app.decide("sec", item).status_code == 200
    app.settle()
    run_id = item["run_id"]
    assert [k for k in kinds(app, run_id) if k[0].startswith(("target", "readback"))] == [
        ("target.invoked", "apply"),
        ("target.accepted", "apply"),
        ("readback.observed", "apply"),
    ]
    (read,) = s.record.entries("readback.observed", run=run_id)
    assert read.data["result"] == "agreement"


# -- each barrier at its boundary ----------------------------------------------------------


def test_before_decision_holds_with_the_step_ready_and_undecided(
    app: TemporalApp, points: Points
) -> None:
    barrier = points.before_decision("assess")
    run_id = start(app, plans.READ_THEN_WRITE)
    barrier.wait_reached()
    assert status(app, run_id, "get") == "succeeded"
    assert status(app, run_id, "assess") == "ready"
    assert app.stores.steps.get(run_id, "assess").policy_decision is None
    record = app.scenario.record
    assert record.entries("decision.started", run=run_id, step="assess")
    assert not record.entries("decision.made", run=run_id, step="assess")
    barrier.release()
    app.settle()
    assert app.run("rita", run_id)["status"] == "completed"
    assert record.entries("decision.made", run=run_id, step="assess")


def test_held_after_approval_has_the_approval_committed_and_nothing_executed(
    app: TemporalApp,
) -> None:
    run_id, item = waiting_for_legal(app)
    approve_and_hold(app, "lee", item)
    (approval,) = app.stores.approvals.for_step(run_id, "mail")
    assert approval.decision == "approved"
    # the step moves on only when the executor picks it up, which the held kick would do
    assert status(app, run_id, "mail") == "awaiting_approval"
    assert attempts(app, run_id, "mail") == []
    assert not app.scenario.record.entries("step.claimed", run=run_id)
    assert release_held(app) == 1
    app.settle()
    assert app.run("rita", run_id)["status"] == "completed"


def test_during_failed_attempt_holds_inside_attempt_one_then_fails_it_unsent(
    app: TemporalApp, points: Points, mail: Mail
) -> None:
    run_id, item = waiting_for_legal(app)
    barrier = points.during_failed_attempt("mail", 1)
    assert app.decide("lee", item).status_code == 200
    barrier.wait_reached()
    assert attempts(app, run_id, "mail") == [(1, "started")]
    assert oracle.invoked(app.scenario.record, run=run_id) == []
    barrier.release()
    app.settle()
    # attempt 1 has an executions row and no invocation: it counts as no dispatch
    assert [a for a, _ in attempts(app, run_id, "mail")] == [1, 2]
    assert app.stores.executions.attempts(run_id, "mail")[0].error == "transient"
    assert oracle.invocations(app.scenario.record, run=run_id) == {"mail": 1}
    assert len(mail.accepted()) == 1


def test_before_invoke_holds_after_the_checks_with_nothing_sent(
    app: TemporalApp, points: Points, mail: Mail
) -> None:
    run_id, item = waiting_for_legal(app)
    barrier = points.before_invoke("mail")
    assert app.decide("lee", item).status_code == 200
    barrier.wait_reached()
    assert status(app, run_id, "mail") == "executing"
    assert attempts(app, run_id, "mail") == [(1, "started")]
    assert oracle.invoked(app.scenario.record, run=run_id) == []
    assert mail.accepted() == []
    barrier.release()
    app.settle()
    (invoked,) = oracle.invoked(app.scenario.record, run=run_id)
    assert invoked.seq > barrier_entry(app, run_id, "step.claimed").seq
    assert len(mail.accepted()) == 1


def barrier_entry(app: TemporalApp, run_id: str, kind: str) -> Any:
    (entry,) = app.scenario.record.entries(kind, run=run_id)
    return entry


def test_inside_target_holds_after_the_server_recorded_it_before_the_reply(
    app: TemporalApp, points: Points, mail: Mail
) -> None:
    run_id, item = waiting_for_legal(app)
    barrier = points.inside_target("mail")
    assert app.decide("lee", item).status_code == 200
    barrier.wait_reached()
    assert len(mail.accepted()) == 1
    assert status(app, run_id, "mail") == "executing"
    assert attempts(app, run_id, "mail") == [(1, "started")]
    barrier.release()
    app.settle()
    assert app.run("rita", run_id)["status"] == "completed"


def test_before_readback_holds_with_the_send_finished_and_unconfirmed(
    app: TemporalApp, points: Points, mail: Mail
) -> None:
    run_id, item = waiting_for_legal(app)
    barrier = points.before_readback("mail")
    assert app.decide("lee", item).status_code == 200
    barrier.wait_reached()
    assert len(mail.accepted()) == 1
    assert attempts(app, run_id, "mail") == [(1, "succeeded")]
    assert not app.scenario.record.entries("readback.observed", run=run_id)
    barrier.release()
    app.settle()
    assert app.run("rita", run_id)["status"] == "completed"
    assert app.scenario.record.entries("readback.observed", run=run_id)


# -- the cancel handshake ------------------------------------------------------------------


def test_stop_registers_and_returns_while_a_pass_holds_the_run_lock(
    app: TemporalApp, points: Points
) -> None:
    # M39 D7: the cancel no longer waits for the run lock. It registers under the cancel gate
    # and returns `pending` while the pass holds the lock; the pass's release commits it.
    barrier = points.before_invoke("get")
    run_id = start(app, plans.READ_THEN_APPROVED)
    barrier.wait_reached()  # the advance pass holds the run lock here
    cancel = send_cancel(app, "rita", run_id)
    record = app.scenario.record
    arrived = barrier_entry(app, run_id, "stop.arrived")
    reply = cancel.wait()
    assert reply == {"http": 200, "status": "running"}
    assert cancel.cancel is not None and cancel.cancel["outcome"] == "pending"
    assert not record.entries("stop.committed", run=run_id)
    barrier.release()
    app.settle()
    registered = barrier_entry(app, run_id, "stop.registered")
    committed = barrier_entry(app, run_id, "stop.committed")
    returned = barrier_entry(app, run_id, "stop.returned")
    sent = barrier_entry(app, run_id, "stop.sent")
    assert sent.seq < arrived.seq < registered.seq < returned.seq < committed.seq
    assert app.run("rita", run_id)["status"] == "cancelled"
    assert [e.data["step"] for e in oracle.dispatched_while_stop_waited(record, run_id)] == ["get"]
    oracle.assert_no_dispatch_after_stop(record, run_id)
