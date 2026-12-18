"""M39 S8: what a person and the trace see of M39 (design D3–D5, D7). A voided approval and its
reason on the run page, with the step shown asking again; the trace's generations, with an
earlier generation's intent superseded and a voided approval never counted."""

from pathlib import Path

from tests.unit.test_authority_check import (
    EXTERNAL,
    LOU,
    asked_again,
    checked,
    decide,
    key,
    pending,
    step,
)
from tests.unit.test_write_readback import ALICE, BOB, Env

from gawe.core.authority import Standing
from gawe.core.statemachine import RunStatus


def view_step(e: Env) -> object:
    (only,) = e.service.get_run(ALICE, e.run_id).steps
    return only


def test_a_voided_approval_shows_with_its_reason_and_the_step_asks_again(tmp_path: Path) -> None:
    e = Env(tmp_path, "mail", args=EXTERNAL)
    reader = checked(e)
    e.advance()
    before = view_step(e)
    assert before.voided_approvals == () and not before.asking_again  # type: ignore[attr-defined]
    reader.lose(BOB.user_id, "legal_reviewer")
    decide(e, pending(e))
    asked_again(e)
    s = view_step(e)
    (voided,) = s.voided_approvals  # type: ignore[attr-defined]
    assert (voided.decided_by, voided.reason) == (BOB.user_id, "approver_lost")
    assert voided.voided_at >= voided.decided_at
    assert s.asking_again and s.status == "awaiting_approval"  # type: ignore[attr-defined]
    assert s.decision is None  # type: ignore[attr-defined]  # the voided approval doesn't count

    decide(e, pending(e), LOU)
    assert e.stores.runs.get(e.run_id).status is RunStatus.COMPLETED
    done = view_step(e)
    assert len(done.voided_approvals) == 1 and not done.asking_again  # type: ignore[attr-defined]
    assert done.decision.decided_by == LOU.user_id  # type: ignore[attr-defined]
    # Review of S8: the step's evidence is generation 1's agreement, not generation 0's refusal.
    shown = done.verification  # type: ignore[attr-defined]
    assert shown is not None
    assert (shown.generation, shown.outcome, shown.operation_key) == (1, "agreement", key(e, 1))


def test_the_trace_joins_every_generation_and_marks_the_earlier_intent_superseded(
    tmp_path: Path,
) -> None:
    e = Env(tmp_path, "mail", args=EXTERNAL)
    reader = checked(e)
    e.advance()
    reader.lose(BOB.user_id, "legal_reviewer")
    decide(e, pending(e))
    asked_again(e)
    reader.people[BOB.user_id] = Standing(True, BOB.roles)
    decide(e, pending(e))
    assert e.stores.runs.get(e.run_id).status is RunStatus.COMPLETED

    t = e.service.step_trace(ALICE, e.run_id, "write")
    assert t.gaps == ()
    assert t.generation == step(e).authorization_generation == 1
    voided = [a for a in t.approvals if a.voided_at is not None]
    assert [(a.void_reason, a.request_seq, a.audited) for a in voided] == [
        ("approver_lost", 1, True)
    ]
    assert [a.request_seq for a in t.approvals] == [1, 2]
    assert t.attempts and all((a.generation, a.operation_key) == (1, key(e, 1)) for a in t.attempts)
    by_generation = {r.generation: r for r in t.readback}
    assert set(by_generation) == {0, 1}
    earlier, sent = by_generation[0], by_generation[1]
    assert (earlier.operation_key, earlier.superseded, earlier.current) == (key(e, 0), True, False)
    assert (sent.operation_key, sent.superseded, sent.current) == (key(e, 1), False, True)
    assert sent.outcome == "agreement"


def test_a_send_relying_only_on_a_voided_approval_is_a_gap(tmp_path: Path) -> None:
    from gawe.api.trace import StepRecords, trace

    e = Env(tmp_path, "mail", args=EXTERNAL)
    reader = checked(e)
    e.advance()
    reader.lose(BOB.user_id, "legal_reviewer")
    decide(e, pending(e))
    reader.people[BOB.user_id] = Standing(True, BOB.roles)
    decide(e, pending(e))
    s, run = step(e), e.stores.runs.get(e.run_id)
    # The fresh approval removed: the send would rest on the voided one alone.
    approvals = [a for a in e.stores.approvals.for_step(e.run_id, "write") if a.voided_at]
    view = trace(
        StepRecords(
            run=run,
            step=s,
            approvals=approvals,
            attempts=e.stores.executions.attempts(e.run_id, "write"),
            readback_jobs=[
                j for j in e.stores.maintenance.for_run("t1", e.run_id) if j.step_id == "write"
            ],
            events=e.stores.audit.events(e.run_id),
            has_readback=True,
            conditions=(),
        ),
        None,
    )
    assert "dispatched_without_approval" in view.gaps


def test_an_approval_read_back_in_another_timezone_is_still_audited(tmp_path: Path) -> None:
    """Review of S8: Postgres returns `expires_at` in its session's timezone; the trace must
    compare the instant, not the spelling, with what `approval.requested` recorded."""
    from datetime import timedelta, timezone

    e = Env(tmp_path, "mail", args=EXTERNAL)
    checked(e)
    e.advance()
    decide(e, pending(e))
    store = e.stores.approvals
    for_run, for_step = store.for_run, store.for_step
    new_york = timezone(timedelta(hours=-5))

    def shifted(records: list) -> list:  # type: ignore[type-arg]
        return [
            r.model_copy(update={"expires_at": r.expires_at.astimezone(new_york)}) for r in records
        ]

    store.for_run = lambda *a, **k: shifted(for_run(*a, **k))  # type: ignore[method-assign]
    store.for_step = lambda *a, **k: shifted(for_step(*a, **k))  # type: ignore[method-assign]
    t = e.service.step_trace(ALICE, e.run_id, "write")
    assert all(a.audited for a in t.approvals) and t.gaps == ()
