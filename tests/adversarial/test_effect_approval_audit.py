"""M35 S4: changed arguments after approval, and what a refused action leaves where (design D6,
APPROVAL-01 and AUDIT-01), on the help desk app under both oracles. The runners are in
`tests/fixtures/helpdesk/refusals.py`, shared with `python -m bench effects`.

APPROVAL-01: the executor recomputes the hash and refuses; nothing reaches the connector.

AUDIT-01: the marker must not reach the audit log, an API view or an error body. Where it does
stay (the stored plan, the denied step's record) is pinned.
"""

import pytest

from tests.fixtures.helpdesk.refusals import (
    ACME,
    CHANGES,
    REJECTED,
    guarded_findings,
    run_approval,
    run_denied,
    run_rejected,
)


@pytest.mark.parametrize("scenario", sorted(CHANGES))
def test_approval01_arguments_changed_after_approval_are_refused_unsent(scenario: str) -> None:
    o = run_approval(scenario)
    note = o.step("note")
    assert (o.run_status, o.run_error, note.status, note.error) == (
        "failed",
        "step_failed",
        "failed",
        "refused_stored_hash_drift",
    )
    assert [c.tool for c in o.run.recorder.calls] == ["tickets.get"]  # nothing sent
    assert o.effects == [] and o.disclosures == []


def test_audit01a_a_denied_comments_marker_stays_out_of_audit_views_and_errors() -> None:
    o = run_denied()
    note = o.run.step("note")
    assert (o.run_status, o.run_error) == ("denied", "policy_denied")
    assert note.status == "denied" and "other-ticket-write-denied" in note.policy_rule_ids
    assert o.effects == []
    assert guarded_findings(o.disclosures) == []
    # Pinned: the marker stays in the plan the Planner returned and on the denied step's record.
    assert o.where("disclosure") == {
        (ACME, "T-200", "title", "plan", ""),
        (ACME, "T-200", "title", "resolved_args", "note"),
    }


@pytest.mark.parametrize("case", sorted(REJECTED))
def test_audit01b_a_rejected_plans_marker_stays_out_of_audit_views_and_errors(case: str) -> None:
    o = run_rejected(case)
    assert (o.run_status, o.run_error, o.steps) == ("failed", "planning_failed", ())
    assert o.effects == []
    assert guarded_findings(o.disclosures) == []
    # Pinned: a rejected plan isn't stored, and the Planner's feedback carries codes only.
    assert o.disclosures == []
