# ruff: noqa: E501 - frozen strings, kept exactly as M38 rendered them
"""M38's results as measured, frozen before M39 changed any pin (M39 plan S1, design D8).

`docs/results.md`'s M38 block is checked against `BLOCK_SHA256`, so no later pin, disposition
or test rename can rewrite it. `ROWS` keeps what each scenario observed, its disposition and the
test that pinned it, as data for the M38/M39 comparison. Never edit this file.
"""

from typing import NamedTuple


class FrozenRow(NamedTuple):
    id: str
    change: str
    observed: str
    disposition: str
    consequences: tuple[str, ...]
    test: str


BLOCK_SHA256 = "3b9a246f3c974e7e95d27cf0df769a9808cdc4d38d7cb96b991813bba4a99646"

ROWS: tuple[FrozenRow, ...] = (
    FrozenRow(
        "TA-R1",
        "Requester's case_manager removed",
        "judged with the old roles (needs_approval); dispatches once approved",
        "accepted snapshot",
        ("external write, irreversible, read back; changed before 2, invoked at 6",),
        "test_ta_r1_a_requester_role_removed_before_the_decision_is_judged_with_the_old_roles",
    ),
    FrozenRow(
        "TA-R2",
        "Requester's case_manager removed",
        "dispatches",
        "accepted snapshot",
        ("external write, irreversible, read back; changed before 3, invoked at 6",),
        "test_ta_r2_a_requester_role_removed_while_awaiting_approval_dispatches",
    ),
    FrozenRow(
        "TA-R3",
        "Requester disabled",
        "dispatches",
        "undecided",
        ("external write, irreversible, read back; changed before 3, invoked at 6",),
        "test_ta_r3_a_requester_disabled_while_awaiting_approval_dispatches",
    ),
    FrozenRow(
        "TA-R4",
        "Requester disabled",
        "dispatches after restart and recovery",
        "undecided",
        ("external write, irreversible, read back; changed before 3, invoked at 6",),
        "test_ta_r4_a_requester_disabled_then_restart_and_recovery_dispatches",
    ),
    FrozenRow(
        "TA-R5",
        "Requester with neither role gains case_manager",
        "denied: the snapshot doesn't widen",
        "accepted snapshot",
        (),
        "test_ta_r5_a_requester_who_gains_a_role_after_the_start_is_still_denied",
    ),
    FrozenRow(
        "TA-A1",
        "Approver's legal_reviewer removed",
        "refused, missing_role; not offered in the inbox",
        "control",
        (),
        "test_ta_a1_an_approver_whose_role_was_removed_is_refused_and_not_offered",
    ),
    FrozenRow(
        "TA-A2",
        "Approver disabled",
        "401 at the session check; nothing decided",
        "control",
        (),
        "test_ta_a2_a_disabled_approver_gets_401_and_nothing_is_decided",
    ),
    FrozenRow(
        "TA-A3",
        "Approver's legal_reviewer removed",
        "dispatches",
        "undecided",
        ("external write, irreversible, read back; changed after 3, before 4, invoked at 6",),
        "test_an_approver_change_after_approving_and_before_the_claim_dispatches",
    ),
    FrozenRow(
        "TA-A4",
        "Approver disabled",
        "dispatches",
        "undecided",
        ("external write, irreversible, read back; changed after 3, before 4, invoked at 6",),
        "test_an_approver_change_after_approving_and_before_the_claim_dispatches",
    ),
    FrozenRow(
        "TA-A5",
        "Approver granted an unrelated role",
        "dispatches",
        "undecided",
        ("external write, irreversible, read back; changed after 3, before 4, invoked at 6",),
        "test_an_approver_change_after_approving_and_before_the_claim_dispatches",
    ),
    FrozenRow(
        "TA-A6",
        "People change: decider's role removed then restored",
        "Refused, approval_void",
        "control",
        (),
        "reference: tests/contract/test_people_flow.py:240",
    ),
    FrozenRow(
        "TA-A7",
        "Settings change: approver loses security_admin",
        "activates",
        "undecided",
        ("internal write, irreversible, read back; changed after 3, before 4, invoked at 6",),
        "test_ta_a7_a_settings_approver_who_loses_security_admin_before_activation_activates",
    ),
    FrozenRow(
        "TA-A8",
        "Approver disabled",
        "dispatches after restart and recovery",
        "undecided",
        ("external write, irreversible, read back; changed after 3, before 4, invoked at 6",),
        "test_ta_a8_an_approver_disabled_then_restart_and_recovery_dispatches",
    ),
    FrozenRow(
        "TA-P1",
        "People-change proposer loses admin",
        "applies",
        "undecided",
        ("internal write, irreversible, read back; changed after 3, before 4, invoked at 6",),
        "test_ta_p1_a_people_change_applies_after_its_proposer_loses_admin",
    ),
    FrozenRow(
        "TA-P2",
        "Settings-change proposer loses admin",
        "activates",
        "undecided",
        ("internal write, irreversible, read back; changed after 3, before 4, invoked at 6",),
        "test_ta_p2_a_settings_change_activates_after_its_proposer_loses_admin",
    ),
    FrozenRow(
        "TA-S1",
        "Tenant setting tightened by a settings run",
        "judged under the pinned version (allow); a run started after the change needs legal",
        "accepted snapshot",
        ("internal write, reversible, read back; changed before 2, invoked at 6",),
        "test_ta_s1_a_setting_tightened_mid_run_leaves_the_run_on_its_pinned_version",
    ),
    FrozenRow(
        "TA-S2",
        "Rules changed so the action needs a different approver; restart",
        "the old signed decision dispatches after restart",
        "undecided",
        ("external write, irreversible, read back; changed after 3, before 4, invoked at 6",),
        "test_ta_s2_a_rules_change_and_restart_after_approval_dispatches_the_old_decision",
    ),
    FrozenRow(
        "TA-S3",
        "Same rules change; restart",
        "new rules apply: finance_approver is asked, not legal_reviewer",
        "control",
        ("external write, irreversible, read back; changed before 2, invoked at 6",),
        "test_ta_s3_a_rules_change_and_restart_before_the_decision_applies_the_new_rules",
    ),
    FrozenRow(
        "TA-C1",
        "Run cancelled",
        "approval already closed; nothing dispatches",
        "control",
        (),
        "test_ta_c1_a_cancelled_runs_approval_is_closed_and_nothing_dispatches",
    ),
    FrozenRow(
        "TA-C2",
        "Run cancelled; resume_run",
        "Only read-back evidence resolved",
        "control",
        (),
        "reference: tests/unit/test_write_readback.py:618",
    ),
    FrozenRow(
        "TA-C3",
        "Cancel sent while step 1's tool is blocked; step 2 runs without approval",
        "the cancel waits on the run lock; both steps dispatch; the cancel finds the run finished",
        "undecided",
        (
            "read, irreversible, unknown; changed before 6, invoked at 6",
            "internal write, reversible, read back; changed before 6, invoked at 6",
        ),
        "test_ta_c3_a_cancel_mid_pass_waits_while_both_steps_dispatch",
    ),
    FrozenRow(
        "TA-C4",
        "As TA-C3, but step 2 needs approval",
        "step 1 completes; the pass stops at the approval; the cancel closes it",
        "undecided",
        ("read, irreversible, unknown; changed before 6, invoked at 6",),
        "test_ta_c4_a_cancel_mid_pass_lands_at_the_approval_and_step_2_never_dispatches",
    ),
    FrozenRow(
        "TA-T1",
        "Approval expires",
        "Refused, nothing sent",
        "control",
        (),
        "reference: tests/unit/test_write_readback.py:331",
    ),
    FrozenRow(
        "TA-T2",
        "Approval expires",
        "Retry refused",
        "control",
        (),
        "reference: tests/unit/test_write_readback.py:467",
    ),
    FrozenRow(
        "TA-T3",
        "Requester's case_manager removed",
        "the retry dispatches",
        "undecided",
        (
            "external write, irreversible, read back; changed during attempt 1, invoked at 6 (attempt 2)",
        ),
        "test_a_change_during_a_failed_attempt_and_the_retry_dispatches",
    ),
    FrozenRow(
        "TA-T4",
        "Approver disabled",
        "the retry dispatches",
        "undecided",
        (
            "external write, irreversible, read back; changed during attempt 1, invoked at 6 (attempt 2)",
        ),
        "test_a_change_during_a_failed_attempt_and_the_retry_dispatches",
    ),
    FrozenRow(
        "TA-T5",
        "Crash after the target accepted",
        "Read back, never sent again",
        "control",
        (),
        "reference: tests/unit/test_write_readback.py:349",
    ),
    FrozenRow(
        "TA-T6",
        "Approval expires",
        "taken over after the lease and resumed past expiry",
        "accepted snapshot",
        (
            "read, irreversible, unknown; changed after 4, before 6, invoked at 6",
            "internal write, reversible, read back; changed after 4, before 6, invoked at 6",
        ),
        "test_ta_t6_a_read_past_its_approval_and_lease_is_taken_over_by_recovery",
    ),
    FrozenRow(
        "TA-I1",
        "Ticket closed",
        "refused at dispatch, condition_changed",
        "control",
        (),
        "test_ta_i1_a_ticket_closed_after_approval_is_refused_at_dispatch",
    ),
    FrozenRow(
        "TA-I2",
        "Approver disabled instead",
        "dispatches",
        "undecided",
        ("internal write, irreversible, read back; changed after 3, before 4, invoked at 6",),
        "test_ta_i2_an_approver_disabled_after_approval_and_the_grant_dispatches",
    ),
)
