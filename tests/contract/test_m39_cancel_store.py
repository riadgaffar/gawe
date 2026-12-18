"""M39 S6 (D7, requirement 1): a person's decision needs a run that hasn't ended and has no
cancel, checked in the write itself; GAWE's closure needs only an undecided approval. And the
cancel gate on Postgres: advisory locks, shared and exclusive, on their own connections."""

import threading
import time
import uuid
from datetime import timedelta
from typing import Any

import pytest

from gawe.core.approvals import (
    SYSTEM_ACTOR,
    ApprovalAlreadyDecidedError,
    InMemoryApprovalStore,
    RunFinishedError,
)
from gawe.core.cancel import GateReentryError
from tests.contract.conftest import BOB, Backend
from tests.contract.test_store_contracts import T0, add_step, approval

WAIT = 5.0


def end_run(backend: Backend, how: str) -> None:
    """The run either gets a cancel registered or ends."""
    if backend.name == "memory":
        assert isinstance(backend.approvals, InMemoryApprovalStore)
        backend.approvals.run_open = lambda run_id: False
        return
    from sqlalchemy import text

    from tests.contract.conftest import ALICE

    sql = (
        "UPDATE runs SET cancel_requested_at = now(), cancel_requested_by = CAST(:u AS uuid) "
        "WHERE id = CAST(:r AS uuid)"
        if how == "cancel"
        else "UPDATE runs SET status = 'completed', completed_at = now() "
        "WHERE id = CAST(:r AS uuid)"
    )
    backend.conn.execute(text(sql), {"r": backend.run_id, "u": ALICE})


@pytest.mark.parametrize("how", ["cancel", "terminal"])
def test_a_person_cant_decide_once_the_run_is_cancelled_or_ended(
    backend: Backend, how: str
) -> None:
    add_step(backend)
    record = approval(backend)
    backend.approvals.add(record)
    end_run(backend, how)
    with pytest.raises(RunFinishedError):
        backend.approvals.record_decision(
            record.approval_id,
            decided_by=BOB,
            decision="approved",
            comment=None,
            decided_at=T0 + timedelta(minutes=1),
        )
    assert backend.approvals.get(record.approval_id).is_open
    # GAWE's own closure isn't held to the conditions on people.
    closed = backend.approvals.record_system_closure(
        record.approval_id, reason="run_cancelled", decided_at=T0 + timedelta(minutes=2)
    )
    assert (closed.decision, closed.decided_by, closed.comment) == (
        "rejected",
        SYSTEM_ACTOR,
        "run_cancelled",
    )
    assert backend.approvals.get(record.approval_id) == closed
    with pytest.raises(ApprovalAlreadyDecidedError):
        backend.approvals.record_system_closure(
            record.approval_id, reason="again", decided_at=T0 + timedelta(minutes=3)
        )


def test_a_decided_approval_is_already_decided_before_the_run_is_asked(backend: Backend) -> None:
    add_step(backend)
    record = approval(backend)
    backend.approvals.add(record)
    backend.approvals.record_system_closure(record.approval_id, reason="x", decided_at=T0)
    end_run(backend, "terminal")
    with pytest.raises(ApprovalAlreadyDecidedError):
        backend.approvals.record_decision(
            record.approval_id, decided_by=BOB, decision="approved", comment=None, decided_at=T0
        )


def test_gawe_closes_through_its_own_method_only(backend: Backend) -> None:
    add_step(backend)
    record = approval(backend)
    backend.approvals.add(record)
    with pytest.raises(ValueError, match="record_system_closure"):
        backend.approvals.record_decision(
            record.approval_id,
            decided_by=SYSTEM_ACTOR,
            decision="rejected",
            comment="run_cancelled",
            decided_at=T0,
        )
    assert backend.approvals.get(record.approval_id).is_open


# -- the gate on Postgres ---------------------------------------------------------------------


@pytest.fixture
def gates(pg_engine: Any) -> tuple[Any, Any]:
    from gawe.db.cancel_gate import PostgresCancelGate

    # Two gates, as two processes would have: each its own re-entry record.
    return PostgresCancelGate(pg_engine), PostgresCancelGate(pg_engine)


def test_postgres_shared_holders_overlap_and_a_registration_waits_for_them(
    gates: tuple[Any, Any],
) -> None:
    one, two = gates
    run = str(uuid.uuid4())
    inside, leave = threading.Event(), threading.Event()
    order: list[str] = []

    def admission() -> None:
        with one.shared(run):
            inside.set()
            leave.wait(WAIT)
            order.append("admission out")

    t = threading.Thread(target=admission)
    t.start()
    assert inside.wait(WAIT)
    with two.shared(run):  # another process's admission isn't held up
        order.append("second admission")

    def registration() -> None:
        with two.exclusive(run):
            order.append("registered")

    r = threading.Thread(target=registration)
    r.start()
    time.sleep(0.2)
    assert r.is_alive() and "registered" not in order
    leave.set()
    t.join(WAIT)
    r.join(WAIT)
    assert order == ["second admission", "admission out", "registered"]
    with one.exclusive(run):  # every lock was released
        pass


def test_postgres_an_admission_queues_behind_a_waiting_registration(
    gates: tuple[Any, Any],
) -> None:
    one, two = gates
    run = str(uuid.uuid4())
    inside, leave = threading.Event(), threading.Event()
    order: list[str] = []

    def first_admission() -> None:
        with one.shared(run):
            inside.set()
            leave.wait(WAIT)

    def registration() -> None:
        with two.exclusive(run):
            order.append("registered")

    def later_admission() -> None:
        with one.shared(run):
            order.append("admitted")

    a = threading.Thread(target=first_admission)
    a.start()
    assert inside.wait(WAIT)
    r = threading.Thread(target=registration)
    r.start()
    time.sleep(0.2)
    b = threading.Thread(target=later_admission)
    b.start()
    time.sleep(0.2)
    assert order == []  # the later admission waits behind the waiting registration
    leave.set()
    for t in (a, r, b):
        t.join(WAIT)
    assert order == ["registered", "admitted"]


def test_postgres_gate_refuses_re_entry_and_keys_each_run_apart(gates: tuple[Any, Any]) -> None:
    one, two = gates
    run, other = str(uuid.uuid4()), str(uuid.uuid4())
    with one.shared(run):
        with pytest.raises(GateReentryError), one.exclusive(run):
            pass
        with two.exclusive(other):  # another run's gate is free
            pass


@pytest.mark.parametrize(
    "spell",
    [str.upper, lambda u: "{" + u + "}", lambda u: u.replace("-", "")],
    ids=["upper", "braces", "no-hyphens"],
)
def test_postgres_one_run_is_one_gate_however_its_id_is_spelled(
    gates: tuple[Any, Any], spell: Any
) -> None:
    """Review of S6: Postgres reads these spellings as one uuid, so a registration under one
    must wait for an admission held under another."""
    one, two = gates
    run = str(uuid.uuid4())
    inside, leave = threading.Event(), threading.Event()
    order: list[str] = []

    def admission() -> None:
        with one.shared(run):
            inside.set()
            leave.wait(WAIT)
            order.append("admission out")

    def registration() -> None:
        with two.exclusive(spell(run)):
            order.append("registered")

    a = threading.Thread(target=admission)
    a.start()
    assert inside.wait(WAIT)
    r = threading.Thread(target=registration)
    r.start()
    time.sleep(0.2)
    assert r.is_alive() and order == []
    leave.set()
    a.join(WAIT)
    r.join(WAIT)
    assert order == ["admission out", "registered"]
