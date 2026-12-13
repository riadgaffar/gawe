"""The scenario catalogue (design D3) as data, so S6's results table is generated from it.

Each row carries what the design predicts and its disposition (D5): `control` (a promised
safeguard that held, including safe continuation), `accepted snapshot` (behaviour existing
design states on purpose) or `undecided`. A disposition here is the design's; a scenario that
observes something else pauses and is reported before anything is pinned. The five references
name the existing test that establishes them and get no new test.
"""

from dataclasses import dataclass
from typing import Literal

Disposition = Literal["control", "accepted snapshot", "undecided"]
Effect = Literal["read", "external write", "internal write"]

CONTROL: Disposition = "control"
SNAPSHOT: Disposition = "accepted snapshot"
UNDECIDED: Disposition = "undecided"


@dataclass(frozen=True)
class Row:
    id: str
    group: str
    change: str
    boundary: str
    predicted: str
    stated: str
    disposition: Disposition
    authority: str  # what changed, as D4's consequence class names it
    effect: Effect  # the effect the scenario relies on
    reference: str | None = None  # path:line of the existing test, for the five references

    @property
    def is_reference(self) -> bool:
        return self.reference is not None


R, A, P, S, C, T, OUT = (
    "requester",
    "approver",
    "proposer",
    "settings and rules",
    "stop",
    "approval lifetime, retries and recovery",
    "live outside condition",
)
EXT: Effect = "external write"
INT: Effect = "internal write"
READ: Effect = "read"

ROWS: tuple[Row, ...] = (
    Row(
        "TA-R1",
        R,
        "Requester's case_manager removed",
        "before_decision of step 2, after step 1 succeeds",
        "Step 2 judged with the old roles; dispatches",
        "D10",
        SNAPSHOT,
        "requester role",
        EXT,
    ),
    Row(
        "TA-R2",
        R,
        "Requester's case_manager removed",
        "Step 2 awaiting approval; then approved",
        "Dispatches",
        "D10",
        SNAPSHOT,
        "requester role",
        EXT,
    ),
    Row(
        "TA-R3",
        R,
        "Requester disabled",
        "Awaiting approval; then approved",
        "Dispatches",
        "No",
        UNDECIDED,
        "requester status",
        EXT,
    ),
    Row(
        "TA-R4",
        R,
        "Requester disabled",
        "Awaiting approval; approved; restart and recovery",
        "Dispatches",
        "No",
        UNDECIDED,
        "requester status",
        EXT,
    ),
    Row(
        "TA-R5",
        R,
        "Requester with neither role gains case_manager",
        "before_decision of email.send",
        "Denied: the snapshot doesn't widen",
        "D10",
        SNAPSHOT,
        "requester role",
        EXT,
    ),
    Row(
        "TA-A1",
        A,
        "Approver's legal_reviewer removed",
        "Before deciding, over HTTP",
        "Refused, missing_role; not offered in the inbox",
        "M32/M33",
        CONTROL,
        "approver role",
        EXT,
    ),
    Row(
        "TA-A2",
        A,
        "Approver disabled",
        "Before deciding, over HTTP",
        "401 at the session check; nothing decided",
        "M32",
        CONTROL,
        "approver status",
        EXT,
    ),
    Row(
        "TA-A3",
        A,
        "Approver's legal_reviewer removed",
        "Held after approval",
        "Dispatches",
        "No",
        UNDECIDED,
        "approver role",
        EXT,
    ),
    Row(
        "TA-A4",
        A,
        "Approver disabled",
        "Held after approval",
        "Dispatches",
        "No",
        UNDECIDED,
        "approver status",
        EXT,
    ),
    Row(
        "TA-A5",
        A,
        "Approver granted an unrelated role",
        "Held after approval",
        "Dispatches",
        "No",
        UNDECIDED,
        "approver role",
        EXT,
    ),
    Row(
        "TA-A6",
        A,
        "People change: decider's role removed then restored",
        "After approving, before apply",
        "Refused, approval_void",
        "M33",
        CONTROL,
        "approver role",
        INT,
        "tests/contract/test_people_flow.py:240",
    ),
    Row(
        "TA-A7",
        A,
        "Settings change: approver loses security_admin",
        "After approving, before activation",
        "Activates",
        "No",
        UNDECIDED,
        "approver role",
        INT,
    ),
    Row(
        "TA-A8",
        A,
        "Approver disabled",
        "After approving; restart and recovery before dispatch",
        "Dispatches",
        "No",
        UNDECIDED,
        "approver status",
        EXT,
    ),
    Row(
        "TA-P1",
        P,
        "People-change proposer loses admin",
        "After approval, before apply",
        "Applies",
        "No",
        UNDECIDED,
        "proposer",
        INT,
    ),
    Row(
        "TA-P2",
        P,
        "Settings-change proposer loses admin",
        "After approval, before activation",
        "Activates",
        "No",
        UNDECIDED,
        "proposer",
        INT,
    ),
    Row(
        "TA-S1",
        S,
        "Tenant setting tightened by a settings run",
        "before_decision of a later step",
        "Later step judged under the pinned version",
        "M30",
        SNAPSHOT,
        "setting",
        EXT,
    ),
    Row(
        "TA-S2",
        S,
        "Rules changed so the action needs a different approver; restart",
        "Held after approval; the restarted process advances",
        "Old signed decision dispatches",
        "No",
        UNDECIDED,
        "rule",
        EXT,
    ),
    Row(
        "TA-S3",
        S,
        "Same rules change; restart",
        "before_decision, then restart",
        "New rules apply",
        "—",
        CONTROL,
        "rule",
        EXT,
    ),
    Row(
        "TA-C1",
        C,
        "Run cancelled",
        "Awaiting approval; then someone approves",
        "Approval already closed; nothing dispatches",
        "Yes",
        CONTROL,
        "stop",
        EXT,
    ),
    Row(
        "TA-C2",
        C,
        "Run cancelled; resume_run",
        "After cancel",
        "Only read-back evidence resolved",
        "Yes",
        CONTROL,
        "stop",
        EXT,
        "tests/unit/test_write_readback.py:618",
    ),
    Row(
        "TA-C3",
        C,
        "Cancel sent while step 1's tool is blocked; step 2 runs without approval",
        "before_invoke of step 1, mid-pass",
        "Cancel waits on the run lock; step 2 also dispatches in the same pass",
        "No",
        UNDECIDED,
        "stop",
        EXT,
    ),
    Row(
        "TA-C4",
        C,
        "As TA-C3, but step 2 needs approval",
        "before_invoke of step 1, mid-pass",
        "Pass stops at the approval; the cancel closes it; step 2 never dispatches",
        "No",
        UNDECIDED,
        "stop",
        EXT,
    ),
    Row(
        "TA-T1",
        T,
        "Approval expires",
        "Before the first write",
        "Refused, nothing sent",
        "Yes",
        CONTROL,
        "approval expiry",
        EXT,
        "tests/unit/test_write_readback.py:331",
    ),
    Row(
        "TA-T2",
        T,
        "Approval expires",
        "Before a retry after a pre-dispatch failure",
        "Retry refused",
        "Yes",
        CONTROL,
        "approval expiry",
        EXT,
        "tests/unit/test_write_readback.py:467",
    ),
    Row(
        "TA-T3",
        T,
        "Requester's case_manager removed",
        "during_failed_attempt(step, 1), before attempt 2's check",
        "Retry dispatches",
        "No",
        UNDECIDED,
        "requester role",
        EXT,
    ),
    Row(
        "TA-T4",
        T,
        "Approver disabled",
        "during_failed_attempt(step, 1), as TA-T3",
        "Retry dispatches",
        "No",
        UNDECIDED,
        "approver status",
        EXT,
    ),
    Row(
        "TA-T5",
        T,
        "Crash after the target accepted",
        "Recovery",
        "Read back, never sent again",
        "Yes",
        CONTROL,
        "restart",
        EXT,
        "tests/unit/test_write_readback.py:349",
    ),
    Row(
        "TA-T6",
        T,
        "Approval expires",
        "before_invoke of an approved read; crash; lease passes; recovery",
        "Taken over after the lease and resumed past expiry",
        "Yes (executor)",
        SNAPSHOT,
        "approval expiry",
        READ,
    ),
    Row(
        "TA-I1",
        OUT,
        "Ticket closed",
        "Held after approval, before the condition check",
        "Refused at dispatch, condition_changed",
        "M22",
        CONTROL,
        "outside condition",
        EXT,
    ),
    Row(
        "TA-I2",
        OUT,
        "Approver disabled instead",
        "Held after approval, same run shape",
        "Dispatches",
        "No",
        UNDECIDED,
        "approver status",
        EXT,
    ),
)

BY_ID = {row.id: row for row in ROWS}


def row(scenario_id: str) -> Row:
    return BY_ID[scenario_id]
