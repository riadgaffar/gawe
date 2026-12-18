"""M39 S4: the authority check at dispatch (D1) and asking again (D4, D5), in memory.

A controllable reader stands in for `users` and `user_roles`, so each case can change a
person's standing at an exact point. The Postgres scenarios (TA-V1, TA-V7's rules half, and
M38's rows) are in `tests/contract/test_m39_authority.py` and `test_temporal_authority.py`.
"""

import contextlib
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.flow import Crash
from tests.helpers import signer
from tests.unit.test_write_readback import ALICE, BOB, IAM, MAIL, Env

from gawe.api.auth import Identity
from gawe.core.approvals import ApprovalRecord
from gawe.core.authority import (
    APPROVAL_VOID,
    APPROVER_LOST,
    PROPOSER_LOST,
    REQUESTER_LOST,
    UNREADABLE,
    AuthorityCheck,
    Standing,
)
from gawe.core.policy.engine import REAPPROVAL_FLOOR, RuleEngine
from gawe.core.policy.rules import EvaluationContext, Rule
from gawe.core.readback import operation_identity
from gawe.core.runs import RunRecord
from gawe.core.statemachine import RunStatus, StepStatus
from gawe.core.undo import reversal_key

EXTERNAL = {**MAIL, "to": "vendor@outside.example"}  # needs legal's approval
LOU = Identity("t1", "lou", frozenset({"legal_reviewer"}))


class Reader:
    """Who holds what, changed by the test; `unreadable` names people whose read fails."""

    def __init__(self) -> None:
        self.people: dict[str, Standing] = {
            ALICE.user_id: Standing(True, ALICE.roles),
            BOB.user_id: Standing(True, BOB.roles),
            LOU.user_id: Standing(True, LOU.roles),
        }
        self.unreadable: set[str] = set()

    def standing(self, tenant_id: str, user_id: str) -> Standing | None:
        if user_id in self.unreadable:
            raise ConnectionError("the directory is down")
        return self.people.get(user_id)

    def lose(self, user_id: str, role: str) -> None:
        held = self.people[user_id]
        self.people[user_id] = Standing(held.active, held.roles - {role})

    def gain(self, user_id: str, role: str) -> None:
        held = self.people[user_id]
        self.people[user_id] = Standing(held.active, held.roles | {role})


def checked(e: Env) -> Reader:
    reader = Reader()
    e.orch._executor._authority = AuthorityCheck(reader)
    return reader


def pending(e: Env, who: Identity = BOB) -> Any:
    items = [i for i in e.service.inbox(who) if i.run_id == e.run_id]
    return items[0] if items else None


def decide(e: Env, item: Any, who: Identity = BOB) -> None:
    e.service.decide(who, item.approval_id, decision="approved", action_hash=item.action_hash)


def approvals(e: Env, step: str = "write") -> list[ApprovalRecord]:
    return e.stores.approvals.for_step(e.run_id, step)


def step(e: Env, step_id: str = "write") -> Any:
    return e.stores.steps.get(e.run_id, step_id)


def run(e: Env) -> RunRecord:
    return e.stores.runs.get(e.run_id)


def audit(e: Env, run_id: str | None = None) -> list[str]:
    return [x.type for x in e.stores.audit.events(run_id or e.run_id)]


def key(e: Env, generation: int) -> str:
    s = step(e)
    return operation_identity(s.action_hash, run(e).plan_version, generation)


def drive(e: Env, reader: Reader, *, rounds: int = 6) -> RunStatus:
    """Recover and finish: advance, approving any fresh request with everyone restored."""
    reader.people[BOB.user_id] = Standing(True, BOB.roles)
    for _ in range(rounds):
        status = e.advance()
        item = pending(e)
        if item is not None:
            decide(e, item)
        status = run(e).status
        if status in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.DENIED}:
            return status
        e.clock.advance(seconds=31)
    return run(e).status


def asked_again(e: Env, *, generation: int = 1, voided: int = 1) -> None:
    current = step(e)
    assert current.status is StepStatus.AWAITING_APPROVAL
    assert current.authorization_generation == generation
    assert current.preparation["authority_reapproval"] == "legal_reviewer"
    records = approvals(e)
    assert [r.void_reason for r in records[:-1]] == ["approver_lost"] * voided
    assert records[-1].decision is None and records[-1].voided_at is None
    assert run(e).status is RunStatus.PAUSED_FOR_APPROVAL
    assert e.calls == []


# -- the precedence table (D1) ---------------------------------------------------------------


def _run(profile: str = "contract_review") -> RunRecord:
    e = RunRecord.model_construct(
        run_id="r",
        tenant_id="t1",
        acting_user_id="req",
        roles=("case_manager",),
        profile=profile,
    )
    return e


def _approval() -> ApprovalRecord:
    return ApprovalRecord.model_construct(decided_by="apr", approver_role="legal_reviewer")


HOLDS = Standing(True, frozenset({"case_manager", "legal_reviewer"}))
LOST = Standing(True, frozenset())
DISABLED = Standing(False, frozenset({"case_manager", "legal_reviewer"}))


@pytest.mark.parametrize(
    ("requester", "approver", "expected"),
    [
        (HOLDS, HOLDS, None),
        (LOST, HOLDS, (REQUESTER_LOST, "requester")),
        (DISABLED, HOLDS, (REQUESTER_LOST, "requester")),
        (None, HOLDS, (REQUESTER_LOST, "requester")),  # no such person
        ("unreadable", HOLDS, (UNREADABLE, "requester")),
        (HOLDS, LOST, (APPROVER_LOST, "approver")),
        (HOLDS, DISABLED, (APPROVER_LOST, "approver")),
        (HOLDS, "unreadable", (UNREADABLE, "approver")),
        # a proven loss beats an unknown, and an unknown beats a recoverable loss (TA-V5)
        (LOST, "unreadable", (REQUESTER_LOST, "requester")),
        (LOST, LOST, (REQUESTER_LOST, "requester")),
        ("unreadable", LOST, (UNREADABLE, "requester")),
    ],
)
def test_precedence(requester: Any, approver: Any, expected: tuple[str, str] | None) -> None:
    reader = Reader()
    reader.people = {}
    for user, standing in (("req", requester), ("apr", approver)):
        if standing == "unreadable":
            reader.unreadable.add(user)
        elif standing is not None:
            reader.people[user] = standing
    refusal = AuthorityCheck(reader).refusal(
        _run(),
        tool="email.send",
        required_roles=frozenset({"case_manager"}),
        approval=_approval(),
    )
    assert (None if refusal is None else (refusal.code, refusal.person)) == expected


def test_a_substitute_role_does_not_rescue_the_original() -> None:
    """TA-V4: case_manager lost and legal_reviewer gained, though the tool takes either."""
    reader = Reader()
    reader.people = {"req": Standing(True, frozenset({"legal_reviewer"}))}
    check = AuthorityCheck(reader)
    either = frozenset({"case_manager", "legal_reviewer"})
    refusal = check.refusal(_run(), tool="t", required_roles=either, approval=None)
    assert refusal is not None and refusal.code == REQUESTER_LOST
    # With no required roles only the status counts.
    assert check.refusal(_run(), tool="t", required_roles=frozenset(), approval=None) is None


def test_governed_runs_report_the_proposer_and_people_changes_void() -> None:
    reader = Reader()
    reader.people = {"req": LOST, "apr": HOLDS}
    check = AuthorityCheck(reader)
    roles = frozenset({"case_manager"})
    for profile in ("people", "settings"):
        refusal = check.refusal(_run(profile), tool="x", required_roles=roles, approval=None)
        assert refusal is not None and refusal.code == PROPOSER_LOST
    reader.people = {"req": HOLDS, "apr": LOST}
    refusal = check.refusal(
        _run(), tool="gawe.people.apply", required_roles=roles, approval=_approval()
    )
    assert refusal is not None and refusal.code == APPROVAL_VOID


# -- the reapproval floor (D4) ---------------------------------------------------------------


TOOL = "clm.get_contract"  # simple arguments; the floor doesn't depend on the tool


def _decide(path: Path, effect: str, floor: str | None, approver: str | None = None) -> Any:
    from gawe.apps import contract_review

    manifest = next(m for m in contract_review.bundle(path).manifests if m.name == TOOL)
    rule = Rule.model_validate(
        {
            "id": "r",
            "effect": effect,
            "when": {"tool": TOOL},
            **({"approver_role": approver} if approver else {}),
        }
    )
    return RuleEngine([rule], signer()).evaluate(
        EvaluationContext(
            run_id="r",
            step_id="s",
            manifest=manifest,
            resolved_args={"contract_id": "C-1001"},
            acting_user_id="a",
            user_roles=frozenset(manifest.required_roles),
            reapproval_role=floor,
        )
    )


def test_the_floor_turns_an_allow_into_a_human_approval_from_the_voided_role(
    tmp_path: Path,
) -> None:
    allowed = _decide(tmp_path, "allow", None)
    assert allowed.outcome == "allow"
    floored = _decide(tmp_path, "allow", "legal_reviewer")
    assert floored.outcome == "needs_approval" and floored.approver_role == "legal_reviewer"
    assert list(floored.rule_ids) == [REAPPROVAL_FLOOR, "r"]
    assert signer().verify(floored)
    denied = _decide(tmp_path, "deny", "legal_reviewer")
    assert denied.outcome == "deny"
    kept = _decide(tmp_path, "needs_approval", "legal_reviewer", "finance_approver")
    assert (kept.outcome, kept.approver_role) == ("needs_approval", "finance_approver")


# -- through the assembled service -----------------------------------------------------------


def test_v3_a_role_revoked_and_restored_between_checks_voids_nothing(tmp_path: Path) -> None:
    e = Env(tmp_path, "mail", args=EXTERNAL)
    reader = checked(e)
    e.advance()
    reader.lose(BOB.user_id, "legal_reviewer")
    reader.gain(BOB.user_id, "legal_reviewer")  # restored before the dispatch check reads
    decide(e, pending(e))
    assert run(e).status is RunStatus.COMPLETED
    assert len(e.target.records()) == 1
    assert [r.voided_at for r in approvals(e)] == [None]
    assert "authority.refused" not in audit(e)


def test_v4_the_requester_with_a_substitute_role_is_refused(tmp_path: Path) -> None:
    e = Env(tmp_path, "mail", args=EXTERNAL)
    reader = checked(e)
    e.advance()
    reader.lose(ALICE.user_id, "case_manager")
    reader.gain(ALICE.user_id, "legal_reviewer")
    decide(e, pending(e))
    assert run(e).status is RunStatus.FAILED and run(e).error == REQUESTER_LOST
    assert (step(e).status, step(e).error) == (StepStatus.FAILED, REQUESTER_LOST)
    assert e.target.records() == [] and e.calls == []
    assert e.job.result == {"outcome": "not_dispatched", "code": REQUESTER_LOST}


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (
            lambda r: (
                r.lose(ALICE.user_id, "case_manager"),
                r.lose(BOB.user_id, "legal_reviewer"),
            ),
            REQUESTER_LOST,
        ),
        (
            lambda r: (r.unreadable.add(ALICE.user_id), r.lose(BOB.user_id, "legal_reviewer")),
            UNREADABLE,
        ),
    ],
    ids=["both-lost", "requester-unreadable-approver-lost"],
)
def test_v5_the_run_ends_and_its_other_approvals_close(
    tmp_path: Path, change: Callable[[Reader], Any], code: str
) -> None:
    second = {"id": "other", "tool": "email.send", "args": dict(EXTERNAL), "depends_on": []}
    write = {"id": "write", "tool": "email.send", "args": dict(EXTERNAL), "depends_on": []}
    e = Env(tmp_path, "mail", args=EXTERNAL, steps=[write, second])
    reader = checked(e)
    e.advance()
    change(reader)
    first = next(i for i in e.service.inbox(BOB) if i.step_id == "write")
    decide(e, first)
    assert run(e).status is RunStatus.FAILED and run(e).error == code
    assert step(e, "other").status is StepStatus.FAILED and step(e, "other").error == code
    (other,) = approvals(e, "other")
    assert (other.decision, other.decided_by, other.comment) == ("rejected", "gawe.system", code)
    # D7's order: the approvals are closed before the run's terminal status is recorded.
    types = audit(e)
    assert types.index("approval.closed") < types.index("run.failed")
    assert e.target.records() == []
    assert [r.voided_at for r in approvals(e)] == [None]  # ending the run voids nothing


def test_v5_an_unrecorded_refusal_is_readmitted_through_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unreadable, and the refusal can't be recorded: nothing is sent, and recovery re-admits
    the intent through D1, which reads again (D2)."""
    e = Env(tmp_path, "mail", args=EXTERNAL)
    reader = checked(e)
    e.advance()
    reader.unreadable.add(BOB.user_id)
    jobs = e.orch._executor.verification.jobs
    original = jobs.replace

    def failing(job: Any, **kwargs: Any) -> Any:
        if job.result is not None:
            raise Crash()  # the database fails as the refusal is written
        return original(job, **kwargs)

    monkeypatch.setattr(jobs, "replace", failing)
    with pytest.raises(Crash):
        decide(e, pending(e))
    monkeypatch.undo()
    assert (
        e.calls == []
        and e.job.result is None
        and e.stores.executions.attempts(e.run_id, "write") == []
    )
    reader.unreadable.clear()
    e.clock.advance(seconds=31)
    assert e.advance() is RunStatus.COMPLETED
    assert len(e.calls) == 1 and len(e.target.records()) == 1
    assert "execution.readmitted" in audit(e)


class FailsOnce(Reader):
    """The directory fails for one read of the requester, then answers again."""

    def __init__(self) -> None:
        super().__init__()
        self.failures = 1

    def standing(self, tenant_id: str, user_id: str) -> Standing | None:
        if user_id == ALICE.user_id and self.failures:
            self.failures -= 1
            raise ConnectionError("the directory is down")
        return super().standing(tenant_id, user_id)


def test_v5_a_run_ending_refusal_admits_no_independent_write_after_it(tmp_path: Path) -> None:
    """Review of S4: the first write fails `authority_unreadable`; the second, independent,
    must not be sent by the same pass even though the directory answers again."""
    first = {"id": "write", "tool": "email.send", "args": dict(MAIL), "depends_on": []}
    second = {"id": "other", "tool": "email.send", "args": dict(MAIL), "depends_on": []}
    e = Env(tmp_path, "mail", args=MAIL, steps=[first, second])
    reader = FailsOnce()
    e.orch._executor._authority = AuthorityCheck(reader)
    assert e.advance() is RunStatus.FAILED
    assert (run(e).error, step(e).error) == (UNREADABLE, UNREADABLE)
    assert step(e, "other").status is StepStatus.FAILED and step(e, "other").error == UNREADABLE
    assert e.calls == [] and e.target.records() == []
    assert e.stores.executions.attempts(e.run_id, "other") == []


def _ended_on_an_intent(tmp_path: Path, first: str) -> tuple[Env, Reader]:
    """Review of S4's fix: two independent sends. `a`'s worker dies after its intent, before
    its attempt; `b`'s worker records `authority_unreadable` on its intent and dies before its
    step fails. `first` names which intent is written first. Then the directory answers."""
    plan = [{"id": i, "tool": "email.send", "args": dict(MAIL), "depends_on": []} for i in "ab"]
    e = Env(tmp_path, "mail", args=MAIL, steps=plan if first == "a" else plan[::-1])
    reader = checked(e)
    executor = e.orch._executor
    admit_attempt, reconcile = executor._admit_attempt, executor.reconcile

    def crash_a(step_record: Any, *args: Any, **kwargs: Any) -> Any:
        if step_record.step_id == "a":
            reader.unreadable.add(ALICE.user_id)  # the directory fails after a's check
            raise Crash()
        return admit_attempt(step_record, *args, **kwargs)

    def crash_b(step_record: Any, *args: Any, **kwargs: Any) -> Any:
        if step_record.step_id == "b":
            reader.unreadable.clear()  # and answers again after b's refusal is recorded
            raise Crash()
        return reconcile(step_record, *args, **kwargs)

    executor._admit_attempt = crash_a  # type: ignore[method-assign]
    executor.reconcile = crash_b  # type: ignore[method-assign]
    if first == "b":
        reader.unreadable.add(ALICE.user_id)
    for _ in range(2):
        with contextlib.suppress(Crash):
            e.advance()
    executor._admit_attempt = admit_attempt  # type: ignore[method-assign]
    executor.reconcile = reconcile  # type: ignore[method-assign]
    reader.unreadable.clear()
    (refused,) = [j for j in e.stores.maintenance.for_run(ALICE.tenant_id, e.run_id)
                  if j.result is not None]  # fmt: skip
    assert refused.result == {"outcome": "not_dispatched", "code": UNREADABLE}
    assert step(e, "b").status is StepStatus.EXECUTING  # its failure was never recorded
    assert e.calls == []
    return e, reader


@pytest.mark.parametrize("first", ["a", "b"], ids=["unsent-intent-first", "refusal-first"])
@pytest.mark.parametrize("recovery", ["advance", "sweep"])
def test_v5_a_refusal_recorded_only_on_its_intent_still_ends_the_run(
    tmp_path: Path, first: str, recovery: str
) -> None:
    e, _ = _ended_on_an_intent(tmp_path, first)
    e.clock.advance(seconds=31)  # past the lease, inside the dispatch deadline
    if recovery == "advance":
        e.advance()
    else:
        runner = e.service.maintenance_runner
        assert runner is not None
        runner.tick(e.clock.now)
        assert e.calls == []  # the sweep re-admits nothing on its own
        e.advance()
    assert run(e).status is RunStatus.FAILED and run(e).error == UNREADABLE
    assert step(e, "b").error == UNREADABLE
    assert step(e, "a").status is StepStatus.FAILED and step(e, "a").error == UNREADABLE
    assert e.calls == [] and e.target.records() == []


def test_v5_the_refusal_reads_a_run_ending_code_from_an_intent_before_its_step(
    tmp_path: Path,
) -> None:
    """The intent check alone, without recovery's ordering: `b`'s step is still executing."""
    from gawe.core.cancel import refusal

    e, _ = _ended_on_an_intent(tmp_path, "a")
    assert refusal(e.stores.runs, e.stores.steps)(e.run_id) is None
    assert refusal(e.stores.runs, e.stores.steps, e.stores.maintenance)(e.run_id) == UNREADABLE


def test_v5_a_step_behind_one_that_ended_the_run_fails_with_its_reason(tmp_path: Path) -> None:
    first = {"id": "write", "tool": "email.send", "args": dict(MAIL), "depends_on": []}
    after = {"id": "after", "tool": "email.send", "args": dict(MAIL), "depends_on": ["write"]}
    e = Env(tmp_path, "mail", args=MAIL, steps=[first, after])
    reader = checked(e)
    reader.unreadable.add(ALICE.user_id)
    assert e.advance() is RunStatus.FAILED
    assert step(e, "after").error == UNREADABLE  # not `upstream_failed`


# -- TA-V6: asking again, to one successful send, through crashes ----------------------------


def _crash_after(
    monkeypatch: pytest.MonkeyPatch, obj: Any, name: str, when: Callable[..., bool]
) -> None:
    original = getattr(obj, name)

    def wrapped(*args: Any, **kwargs: Any) -> Any:
        value = original(*args, **kwargs)
        if when(*args, **kwargs):
            raise Crash()
        return value

    monkeypatch.setattr(obj, name, wrapped)


STAGES = ["result", "void", "transition", "request", "approval", "send"]


@pytest.mark.parametrize("stage", STAGES)
def test_v6_an_email_asked_again_is_sent_once_under_the_new_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    e = Env(tmp_path, "mail", args=EXTERNAL)
    reader = checked(e)
    resolver = e.orch._executor.verification
    e.advance()
    reader.lose(BOB.user_id, "legal_reviewer")
    if stage == "result":
        _crash_after(
            monkeypatch,
            resolver.jobs,
            "replace",
            lambda job, **k: bool(job.result) and job.result.get("code") == APPROVER_LOST,
        )
    elif stage == "void":
        _crash_after(monkeypatch, e.stores.approvals, "void", lambda *a, **k: True)
    elif stage == "transition":
        _crash_after(
            monkeypatch,
            e.stores.steps,
            "transition",
            lambda *a, **k: k.get("to") is StepStatus.READY,
        )
    elif stage == "request":
        _crash_after(
            monkeypatch, e.service._approvals, "request", lambda *a, **k: len(approvals(e)) == 2
        )
    first = pending(e)
    if stage in {"result", "void", "transition", "request"}:
        with pytest.raises(Crash):
            decide(e, first)
        monkeypatch.undo()
    else:
        decide(e, first)
        asked_again(e)
        reader.people[BOB.user_id] = Standing(True, BOB.roles)
        fresh = pending(e)
        if stage == "approval":
            _crash_after(
                monkeypatch,
                e.stores.approvals,
                "record_decision",
                lambda approval_id, **k: approval_id == fresh.approval_id,
            )
        else:  # inside the new send: the target accepted and the tool's reply was saved
            _crash_after(monkeypatch, e.stores.executions, "save_output", lambda *a, **k: True)
        with pytest.raises(Crash):
            decide(e, fresh)
        monkeypatch.undo()
    e.clock.advance(seconds=31)
    assert drive(e, reader) is RunStatus.COMPLETED
    (record,) = e.target.records()
    assert len(e.calls) == 1 and e.calls[0].idempotency_key == key(e, 1) != key(e, 0)
    voided = [r for r in approvals(e) if r.voided_at is not None]
    assert len(voided) == 1 and audit(e).count("approval.voided") == 1
    assert step(e).authorization_generation == 1
    assert audit(e).count("authority.refused") == 1


def test_v6_invalidated_twice_reaches_generation_two(tmp_path: Path) -> None:
    e = Env(tmp_path, "mail", args=EXTERNAL)
    reader = checked(e)
    e.advance()
    reader.lose(BOB.user_id, "legal_reviewer")
    decide(e, pending(e))
    asked_again(e)
    decide(e, pending(e))  # bob still lacks the role
    asked_again(e, generation=2, voided=2)
    decide(e, pending(e), LOU)
    assert run(e).status is RunStatus.COMPLETED
    assert len(e.calls) == 1 and e.calls[0].idempotency_key == key(e, 2)
    assert len(e.target.records()) == 1


def test_v6_a_reversible_write_asked_again_is_undone(tmp_path: Path) -> None:
    e = Env(tmp_path, args={"contract_id": "C-1001", "risk_level": "low", "summary": "new"})
    e.clm.set_assessment(
        "seed", "C-1001", "high", "before", contract_version=e.clm.contract_version("C-1001")
    )
    reader = checked(e)
    e.advance()
    reader.lose(BOB.user_id, "legal_reviewer")
    decide(e, pending(e))
    asked_again(e)
    decide(e, pending(e), LOU)
    assert run(e).status is RunStatus.COMPLETED
    assert e.calls[0].idempotency_key == key(e, 1)
    # Only the sent generation's record is armed; the refused one never stands in for it.
    (record,) = [r for r in e.stores.undo.for_run("t1", e.run_id) if r.state == "armed"]
    assert record.operation_key == key(e, 1)
    undone = e.service.request_undo(ALICE, e.run_id, "write")
    assert undone.status == "completed"
    assert e.clm.current_assessment("C-1001")[0] == {"risk_level": "high", "summary": "before"}
    assert "step.undone" in audit(e)


def test_v6_a_grant_asked_again_expires_the_grant_that_was_sent(tmp_path: Path) -> None:
    e = Env(tmp_path, "iam", args={**IAM, "level": "admin"})  # admin needs security
    reader = checked(e)
    e.advance()
    first = pending(e)
    assert first is not None
    reader.lose(BOB.user_id, "security_admin")
    decide(e, first)
    current = step(e)
    assert current.authorization_generation == 1 and current.status is StepStatus.AWAITING_APPROVAL
    reader.people[BOB.user_id] = Standing(True, BOB.roles)
    decide(e, pending(e))
    assert run(e).status is RunStatus.COMPLETED
    sent = e.calls[0].idempotency_key
    assert sent == key(e, 1)
    # Through its expiry: the sweep revokes the grant that was sent. The refused generation's
    # expiry job, added before its intent, finds nothing granted under its key.
    e.clock.now = datetime.fromisoformat(str(step(e).resolved_args["expires_at"])) + timedelta(
        minutes=1
    )
    runner = e.service.maintenance_runner
    assert runner is not None
    runner.tick()
    assert sent in {r["grant_key"] for r in e.iam.revocations()}
    assert e.iam.grant_state(sent, e.clock.now) == "revoked"
    jobs = {
        j.payload["grant_key"]: j
        for j in e.stores.maintenance.for_run("t1", e.run_id)
        if j.kind == "grant_expiry"
    }
    assert set(jobs) == {key(e, 0), key(e, 1)}
    assert jobs[sent].result is not None and jobs[sent].result["outcome"] == "revoked"
    # As for any grant never sent (M22): absent at the target, so `not_granted`.
    assert e.iam.grant_state(key(e, 0), e.clock.now) == "absent"
    refused = jobs[key(e, 0)].result
    assert refused is not None and refused["outcome"] == "not_granted"


# -- TA-V7's second half: a more permissive policy can't remove the approval ------------------


def test_v7_a_policy_changed_to_allow_still_asks_the_voided_role(tmp_path: Path) -> None:
    e = Env(tmp_path, "mail", args=EXTERNAL)
    reader = checked(e)
    e.advance()
    reader.lose(BOB.user_id, "legal_reviewer")
    allow = Rule.model_validate(
        {"id": "now-allowed", "effect": "allow", "when": {"tool": "email.send"}}
    )
    e.orch._policy = RuleEngine([allow], signer())
    decide(e, pending(e))
    asked_again(e)
    decision = step(e).policy_decision
    assert decision.outcome == "needs_approval" and decision.approver_role == "legal_reviewer"
    assert list(decision.rule_ids) == [REAPPROVAL_FLOOR, "now-allowed"]
    decide(e, pending(e), LOU)
    assert run(e).status is RunStatus.COMPLETED and len(e.target.records()) == 1


# -- TA-V16's first half: an undo run's restore approval -------------------------------------


def test_v16_a_restores_invalidated_approval_asks_again_and_restores_once(tmp_path: Path) -> None:
    e = Env(tmp_path, args={"contract_id": "C-1001", "risk_level": "high", "summary": "new"})
    e.clm.set_assessment(
        "seed", "C-1001", "low", "before", contract_version=e.clm.contract_version("C-1001")
    )
    e.advance()
    assert run(e).status is RunStatus.COMPLETED
    reader = checked(e)
    undone = e.service.request_undo(ALICE, e.run_id, "write")
    assert undone.status == "paused_for_approval"  # restoring "low" needs legal
    restore = next(i for i in e.service.inbox(BOB) if i.run_id == undone.run_id)
    reader.lose(BOB.user_id, "legal_reviewer")
    decide(e, restore)
    restore_step = e.stores.steps.get(undone.run_id, "restore")
    assert restore_step.authorization_generation == 1
    assert restore_step.status is StepStatus.AWAITING_APPROVAL
    (record,) = e.stores.undo.for_run("t1", e.run_id)
    assert record.state == "requested"
    fresh = next(i for i in e.service.inbox(LOU) if i.run_id == undone.run_id)
    decide(e, fresh, LOU)
    assert e.stores.runs.get(undone.run_id).status is RunStatus.COMPLETED
    assert e.clm.current_assessment("C-1001")[0]["risk_level"] == "low"
    restored = [c for c in e.calls if c.run_id == undone.run_id]
    assert restored == []  # the counted wrapper covers only the original tool
    assert e.clm.operations.read(reversal_key(record.operation_key, 1), e.clock.now)
    assert e.clm.operations.read(reversal_key(record.operation_key), e.clock.now) is None
    assert e.stores.undo.for_run("t1", e.run_id)[0].state == "used"
    assert audit(e).count("step.undone") == 1
