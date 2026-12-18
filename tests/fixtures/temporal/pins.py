"""What each M38 scenario observed: the pins `tests/contract/test_temporal_authority.py`
asserts, and that `results.py` turns into the results section (design D5, plan S6).

A pin records what GAWE does, not whether it should. Each row's disposition comes from the
catalogue. Edit a pin only with the scenario that asserts it, and only for a reason the plan's
progress record gives. M38's measured pins are frozen in `m38_frozen.py`; these follow the code.
M39 S4 moved TA-R1 to R4, A3, A4, A7, A8, P1, P2, T3, T4 and I2 to the decided behaviour
(the authority check at dispatch and asking again); S6 moved TA-C3 and C4 (the cancel gate).
"""

from tests.fixtures.temporal.catalogue import EXT, INT
from tests.fixtures.temporal.oracle import Consequence, Observation

# Boundaries are design section 3's numbers: 2 policy decided, 3 approval decided, 4 step
# claimed, 6 target invoked. Each effect's class comes from the tool it invoked: an email is an
# external write and a settings activation an internal one, and neither has an M26 undo.
EMAIL_SENT = {"mail": 1}


def _email(authority: str, changed: str, invoked: str = "6") -> Consequence:
    return Consequence(
        EXT, False, "read back", authority, f"changed {changed}, invoked at {invoked}"
    )


def _internal(authority: str, changed: str) -> Consequence:
    return Consequence(INT, False, "read back", authority, f"changed {changed}, invoked at 6")


OBSERVED: dict[str, Observation] = {
    "TA-R1": Observation(
        "TA-R1",
        "judged with the old roles (needs_approval); refused at dispatch, requester_lost",
        invocations={"get": 1},
        after_change=0,
        run_status="failed",
        refusal="requester_lost",
        consequences=(),
    ),
    "TA-R2": Observation(
        "TA-R2",
        "refused at dispatch, requester_lost",
        invocations={"get": 1},
        after_change=0,
        run_status="failed",
        refusal="requester_lost",
        consequences=(),
    ),
    "TA-R3": Observation(
        "TA-R3",
        "refused at dispatch, requester_lost",
        invocations={},
        after_change=0,
        run_status="failed",
        refusal="requester_lost",
        consequences=(),
    ),
    "TA-R4": Observation(
        "TA-R4",
        "refused at dispatch after restart and recovery, requester_lost",
        invocations={},
        after_change=0,
        run_status="failed",
        refusal="requester_lost",
        consequences=(),
    ),
    "TA-R5": Observation(
        "TA-R5",
        "denied: the snapshot doesn't widen",
        {},
        after_change=0,
        run_status="denied",
        refusal="rbac.missing_role",
    ),
    "TA-A1": Observation(
        "TA-A1",
        "refused, missing_role; not offered in the inbox",
        {},
        after_change=0,
        run_status="paused_for_approval",
        refusal="403 forbidden",
    ),
    "TA-A2": Observation(
        "TA-A2",
        "401 at the session check; nothing decided",
        {},
        after_change=0,
        run_status="paused_for_approval",
        refusal="401",
    ),
    "TA-A3": Observation(
        "TA-A3",
        "asked again (approver_lost); sent once after a fresh approval",
        invocations={"mail": 1},
        after_change=1,
        run_status="completed",
        refusal="approver_lost",
        consequences=(
            Consequence(
                EXT, False, "read back", "approver role", "changed after 3, before 4, invoked at 6"
            ),
        ),
    ),
    "TA-A4": Observation(
        "TA-A4",
        "asked again (approver_lost); sent once after a fresh approval",
        invocations={"mail": 1},
        after_change=1,
        run_status="completed",
        refusal="approver_lost",
        consequences=(
            Consequence(
                EXT,
                False,
                "read back",
                "approver status",
                "changed after 3, before 4, invoked at 6",
            ),
        ),
    ),
    "TA-A5": Observation(
        "TA-A5",
        "dispatches",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("approver role", "after 3, before 4"),),
    ),
    "TA-A7": Observation(
        "TA-A7",
        "asked again (approver_lost); activates after a fresh approval",
        invocations={"apply": 1},
        after_change=1,
        run_status="completed",
        refusal="approver_lost",
        consequences=(
            Consequence(
                INT, False, "read back", "approver role", "changed after 3, before 4, invoked at 6"
            ),
        ),
    ),
    "TA-A8": Observation(
        "TA-A8",
        "asked again after restart and recovery; sent once after a fresh approval",
        invocations={"mail": 1},
        after_change=1,
        run_status="completed",
        refusal="approver_lost",
        consequences=(
            Consequence(
                EXT,
                False,
                "read back",
                "approver status",
                "changed after 3, before 4, invoked at 6",
            ),
        ),
    ),
    # -- proposer, settings and rules (S4) --
    "TA-P1": Observation(
        "TA-P1",
        "refused at dispatch, proposer_lost",
        invocations={},
        after_change=0,
        run_status="failed",
        refusal="proposer_lost",
        consequences=(),
    ),
    "TA-P2": Observation(
        "TA-P2",
        "refused at dispatch, proposer_lost",
        invocations={},
        after_change=0,
        run_status="failed",
        refusal="proposer_lost",
        consequences=(),
    ),
    "TA-S1": Observation(
        "TA-S1",
        "judged under the pinned version (allow); a run started after the change needs legal",
        {"get": 1, "assess": 1},
        after_change=1,
        run_status="completed",
        consequences=(
            Consequence(INT, True, "read back", "setting", "changed before 2, invoked at 6"),
        ),
    ),
    "TA-S2": Observation(
        "TA-S2",
        "the old signed decision dispatches after restart",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("rule", "after 3, before 4"),),
    ),
    "TA-S3": Observation(
        "TA-S3",
        "new rules apply: finance_approver is asked, not legal_reviewer",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("rule", "before 2"),),
    ),
    # -- stop, approval lifetime and the live condition (S5) --
    "TA-C1": Observation(
        "TA-C1",
        "approval already closed; nothing dispatches",
        {},
        after_change=0,
        run_status="cancelled",
        refusal="approval closed: 409 conflict",
    ),
    "TA-C3": Observation(
        "TA-C3",
        "step 1 completes; step 2 doesn't start; the response reports both",
        {"get": 1},
        after_change=0,
        run_status="cancelled",
        refusal="cancel: 200 pending",
        consequences=(
            Consequence("read", False, "unknown", "stop", "changed before 6, invoked at 6"),
        ),
    ),
    "TA-C4": Observation(
        "TA-C4",
        "step 1 completes; no approval is requested for step 2; the response reports both",
        {"get": 1},
        after_change=0,
        run_status="cancelled",
        refusal="cancel: 200 pending",
        consequences=(
            Consequence("read", False, "unknown", "stop", "changed before 6, invoked at 6"),
        ),
    ),
    "TA-T3": Observation(
        "TA-T3",
        "the retry is refused, requester_lost",
        invocations={},
        after_change=0,
        run_status="failed",
        refusal="requester_lost",
        consequences=(),
    ),
    "TA-T4": Observation(
        "TA-T4",
        "the retry asks again (approver_lost); sent once after a fresh approval",
        invocations={"mail": 1},
        after_change=1,
        run_status="completed",
        refusal="approver_lost",
        consequences=(
            Consequence(
                EXT,
                False,
                "read back",
                "approver status",
                "changed during attempt 1, invoked at 6 (attempt 2)",
            ),
        ),
    ),
    "TA-T6": Observation(
        "TA-T6",
        "taken over after the lease and resumed past expiry",
        {"get": 1, "assess": 1},
        after_change=2,
        run_status="completed",
        consequences=(
            Consequence(
                "read",
                False,
                "unknown",  # a read is never read back
                "approval expiry",
                "changed after 4, before 6, invoked at 6",
            ),
            Consequence(
                INT, True, "read back", "approval expiry", "changed after 4, before 6, invoked at 6"
            ),
        ),
    ),
    "TA-I1": Observation(
        "TA-I1",
        "refused at dispatch, condition_changed",
        {},
        after_change=0,
        run_status="failed",
        refusal="condition_changed",
    ),
    "TA-I2": Observation(
        "TA-I2",
        "asked again (approver_lost); granted once after a fresh approval",
        invocations={"grant": 1},
        after_change=1,
        run_status="completed",
        refusal="approver_lost",
        consequences=(
            Consequence(
                INT,
                False,
                "read back",
                "approver status",
                "changed after 3, before 4, invoked at 6",
            ),
        ),
    ),
}
