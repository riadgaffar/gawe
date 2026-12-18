"""M39 S2 (design D3): a durable request order, only the latest request authorizes, and a voided
approval never authorizes again. TA-V2 runs through the executor's real dispatch check."""

from datetime import timedelta

import pytest
from tests.flow import ALICE, BOB, EXTERNAL_EMAIL, RUN, Flow

from gawe.core.approvals import ApprovalNotGrantedError, ApprovalNotVoidableError, ApprovalRecord
from gawe.core.executor import ExecutionRefusedError
from gawe.core.models import PolicyDecision


def awaiting(flow: Flow) -> PolicyDecision:
    decision = flow.judge("contracts.send_email", EXTERNAL_EMAIL)
    assert decision.outcome == "needs_approval"
    flow.add_step(decision, "contracts.send_email", EXTERNAL_EMAIL)
    return decision


def ask(flow: Flow, decision: PolicyDecision) -> ApprovalRecord:
    return flow.approvals.request(run_id=RUN, decision=decision, requested_by=ALICE.user_id)


def decide(flow: Flow, record: ApprovalRecord, decision: str) -> ApprovalRecord:
    return flow.approvals.decide(
        record.approval_id,
        decider=BOB,
        decision=decision,  # type: ignore[arg-type]
        action_hash=record.action_hash,
    )


def state(flow: Flow, decision: PolicyDecision) -> str:
    return flow.approvals.state_for(
        run_id=RUN, step_id=decision.step_id, action_hash=decision.action_hash
    ).state


# --------------------------------------------------------------------------------- TA-V2


@pytest.mark.parametrize("gap", [timedelta(0), timedelta(seconds=1)], ids=["equal", "distinct"])
def test_ta_v2_an_older_approval_never_authorizes_once_a_newer_request_exists(
    gap: timedelta,
) -> None:
    flow = Flow()
    decision = awaiting(flow)
    flow.approve(decision)  # the older request: approved, and the step moved on
    flow.clock.advance(seconds=gap.total_seconds())
    newer = ask(flow, decision)  # the latest request for the same action: pending

    assert state(flow, decision) == "pending"
    with pytest.raises(ExecutionRefusedError, match="approval_missing"):
        flow.executor.execute(RUN, decision.step_id, decision)

    decide(flow, newer, "rejected")
    assert state(flow, decision) == "rejected"
    with pytest.raises(ExecutionRefusedError, match="approval_missing"):
        flow.executor.execute(RUN, decision.step_id, decision)
    assert flow.connector.calls == []


def test_requests_made_at_the_same_moment_keep_the_order_they_were_made() -> None:
    flow = Flow()
    decision = awaiting(flow)
    first = ask(flow, decision)
    decide(flow, first, "rejected")
    second = ask(flow, decision)
    found = flow.approval_store.for_step(RUN, decision.step_id)
    assert [r.approval_id for r in found] == [first.approval_id, second.approval_id]
    assert [r.request_seq for r in found] == [1, 2]
    assert first.requested_at == second.requested_at


# ------------------------------------------------- require_approved agrees with state_for


@pytest.mark.parametrize("latest", ["pending", "approved", "rejected", "voided", "expired"])
def test_dispatch_is_authorized_exactly_when_state_for_says_approved(latest: str) -> None:
    flow = Flow()
    decision = awaiting(flow)
    older = ask(flow, decision)
    decide(flow, older, "approved")
    record = ask(flow, decision)
    if latest in ("approved", "voided"):
        decide(flow, record, "approved")
    if latest == "rejected":
        decide(flow, record, "rejected")
    if latest == "voided":
        flow.approvals.void(record.approval_id, reason="approver_lost")
    if latest == "expired":
        flow.clock.advance(hours=2)

    assert state(flow, decision) == latest
    check = {"run_id": RUN, "step_id": decision.step_id, "action_hash": decision.action_hash}
    if latest == "approved":
        assert flow.approvals.require_approved(**check).approval_id == record.approval_id
    else:
        with pytest.raises(ApprovalNotGrantedError):
            flow.approvals.require_approved(**check)


def test_resuming_an_admitted_attempt_ignores_only_the_expiry() -> None:
    flow = Flow()
    decision = awaiting(flow)
    record = decide(flow, ask(flow, decision), "approved")
    flow.clock.advance(hours=2)
    check = {"run_id": RUN, "step_id": decision.step_id, "action_hash": decision.action_hash}
    assert flow.approvals.require_approved(**check, enforce_expiry=False) == record
    flow.approvals.void(record.approval_id, reason="approver_lost")
    with pytest.raises(ApprovalNotGrantedError, match="voided"):
        flow.approvals.require_approved(**check, enforce_expiry=False)


# ------------------------------------------------------------------------------- voiding


def test_a_voided_approval_never_authorizes_again_and_is_audited_once() -> None:
    flow = Flow()
    decision = awaiting(flow)
    record = decide(flow, ask(flow, decision), "approved")
    voided = flow.approvals.void(record.approval_id, reason="approver_lost")
    assert (voided.void_reason, voided.voided_at) == ("approver_lost", flow.clock())

    # A retry after a crash: unchanged, and the event isn't recorded twice.
    flow.clock.advance(seconds=5)
    assert flow.approvals.void(record.approval_id, reason="approver_lost") == voided
    assert flow.audit_types().count("approval.voided") == 1

    assert state(flow, decision) == "voided"
    with pytest.raises(ExecutionRefusedError, match="approval_missing"):
        flow.executor.execute(RUN, decision.step_id, decision)
    assert flow.connector.calls == []


def test_only_an_approval_is_voided_once_for_one_reason() -> None:
    flow = Flow()
    decision = awaiting(flow)
    pending = ask(flow, decision)
    with pytest.raises(ApprovalNotVoidableError):
        flow.approvals.void(pending.approval_id, reason="approver_lost")
    rejected = decide(flow, pending, "rejected")
    with pytest.raises(ApprovalNotVoidableError):
        flow.approvals.void(rejected.approval_id, reason="approver_lost")
    approved = decide(flow, ask(flow, decision), "approved")
    flow.approvals.void(approved.approval_id, reason="approver_lost")
    with pytest.raises(ApprovalNotVoidableError, match="already voided"):
        flow.approvals.void(approved.approval_id, reason="ambiguous_order")
    assert "approval.voided" in flow.audit_types()
