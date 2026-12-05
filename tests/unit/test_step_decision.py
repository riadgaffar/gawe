"""M34 S2: which approval decides what a step shows (design D1), and how GAWE's closures are told
apart from a person's reason (D3)."""

from datetime import UTC, datetime, timedelta

import pytest

from gawe.api.service import _decision_view
from gawe.core.approvals import SYSTEM_ACTOR, ApprovalRecord, step_decision
from gawe.core.statemachine import RUN_TERMINAL

H, OTHER = "a" * 64, "b" * 64
T0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def request(minutes: int, action_hash: str = H, **decided: object) -> ApprovalRecord:
    at = T0 + timedelta(minutes=minutes)
    fields: dict[str, object] = {
        "approval_id": f"a{minutes}",
        "run_id": "r1",
        "step_id": "mail",
        "action_hash": action_hash,
        "approver_role": "legal_reviewer",
        "requested_by": "alice",
        "requested_at": at,
        "expires_at": at + timedelta(hours=1),
    }
    if decided:
        fields.update(decided_at=at + timedelta(minutes=1), **decided)
    return ApprovalRecord(**fields)  # type: ignore[arg-type]


def test_nothing_requested_or_decided_shows_nothing() -> None:
    assert step_decision([], H) is None
    assert step_decision([request(0)], H) is None  # open
    assert step_decision([request(0, decided_by="bob", decision="approved")], None) is None


def test_the_latest_request_for_the_current_action_counts() -> None:
    old = request(0, decided_by="bob", decision="rejected", comment="first")
    new = request(5, decided_by="bob", decision="approved", comment="second")
    assert step_decision([new, old], H) == new


def test_an_older_decision_is_hidden_while_a_newer_request_is_open() -> None:
    old = request(0, decided_by="bob", decision="approved", comment="earlier")
    assert step_decision([old, request(5)], H) is None


def test_a_superseded_snapshot_never_counts() -> None:
    superseded = request(
        0,
        OTHER,
        decided_by=SYSTEM_ACTOR,
        decision="rejected",
        comment="recipient_snapshot_superseded",
    )
    assert step_decision([superseded], H) is None
    current = request(5, decided_by="bob", decision="approved")
    assert step_decision([superseded, current], H) == current


def test_a_persons_reason_is_a_comment() -> None:
    view = _decision_view(request(0, decided_by="bob", decision="rejected", comment="no"))
    assert view is not None
    assert (view.outcome, view.decided_by, view.comment, view.closed_because) == (
        "rejected",
        "bob",
        "no",
        None,
    )


@pytest.mark.parametrize("status", sorted(s.value for s in RUN_TERMINAL))
def test_each_way_a_run_ends_is_a_closure_code_never_a_comment(status: str) -> None:
    code = f"run_{status}"
    view = _decision_view(request(0, decided_by=SYSTEM_ACTOR, decision="rejected", comment=code))
    assert view is not None and view.decided_by == SYSTEM_ACTOR
    assert view.closed_because == code and view.comment is None
