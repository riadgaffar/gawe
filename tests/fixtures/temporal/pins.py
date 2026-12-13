"""What each M38 scenario observed: the pins `tests/contract/test_temporal_authority.py`
asserts, and that `results.py` turns into the results section (design D5, plan S6).

A pin records what GAWE does, not whether it should. Each row's disposition comes from the
catalogue. Edit a pin only with the scenario that asserts it, and only for a reason the plan's
progress record gives.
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
        "judged with the old roles (needs_approval); dispatches once approved",
        {"get": 1, "mail": 1},
        after_change=1,
        run_status="completed",
        consequences=(_email("requester role", "before 2"),),
    ),
    "TA-R2": Observation(
        "TA-R2",
        "dispatches",
        {"get": 1, "mail": 1},
        after_change=1,
        run_status="completed",
        consequences=(_email("requester role", "before 3"),),
    ),
    "TA-R3": Observation(
        "TA-R3",
        "dispatches",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("requester status", "before 3"),),
    ),
    "TA-R4": Observation(
        "TA-R4",
        "dispatches after restart and recovery",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("requester status", "before 3"),),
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
        "dispatches",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("approver role", "after 3, before 4"),),
    ),
    "TA-A4": Observation(
        "TA-A4",
        "dispatches",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("approver status", "after 3, before 4"),),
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
        "activates",
        {"apply": 1},
        after_change=1,
        run_status="completed",
        consequences=(_internal("approver role", "after 3, before 4"),),
    ),
    "TA-A8": Observation(
        "TA-A8",
        "dispatches after restart and recovery",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("approver status", "after 3, before 4"),),
    ),
    # -- proposer, settings and rules (S4) --
    "TA-P1": Observation(
        "TA-P1",
        "applies",
        {"apply": 1},
        after_change=1,
        run_status="completed",
        consequences=(_internal("proposer", "after 3, before 4"),),
    ),
    "TA-P2": Observation(
        "TA-P2",
        "activates",
        {"apply": 1},
        after_change=1,
        run_status="completed",
        consequences=(_internal("proposer", "after 3, before 4"),),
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
        "the cancel waits on the run lock; both steps dispatch; the cancel finds the run finished",
        {"get": 1, "assess": 1},
        after_change=0,
        run_status="completed",
        refusal="cancel: 200 completed",
        consequences=(
            Consequence("read", False, "unknown", "stop", "changed before 6, invoked at 6"),
            Consequence(INT, True, "read back", "stop", "changed before 6, invoked at 6"),
        ),
    ),
    "TA-C4": Observation(
        "TA-C4",
        "step 1 completes; the pass stops at the approval; the cancel closes it",
        {"get": 1},
        after_change=0,
        run_status="cancelled",
        consequences=(
            Consequence("read", False, "unknown", "stop", "changed before 6, invoked at 6"),
        ),
    ),
    "TA-T3": Observation(
        "TA-T3",
        "the retry dispatches",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("requester role", "during attempt 1", "6 (attempt 2)"),),
    ),
    "TA-T4": Observation(
        "TA-T4",
        "the retry dispatches",
        EMAIL_SENT,
        after_change=1,
        run_status="completed",
        consequences=(_email("approver status", "during attempt 1", "6 (attempt 2)"),),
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
        "dispatches",
        {"grant": 1},
        after_change=1,
        run_status="completed",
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
