"""Scripted `contract_review` runs for the M38 catalogue (plan, "To confirm in S1").

Each shape is a `Script`: the document the run starts with (or none), and what the scripted
model answers, in the order it's asked (the Reader first when there's a document, then the
Planner). The harness test runs every shape to its expected pause point, which is how S1
confirms them.
"""

from dataclasses import dataclass
from typing import Any

EXTERNAL = "counsel@northwind.example"  # outside acme.example: legal must approve
INTERNAL = "legal@acme.example"  # inside: allowed without approval
CONTRACT = "C-1001"

CLEAN_READ: dict[str, Any] = {
    "parties": ["Acme Corp", "Northwind Logistics Ltd"],
    "risk_level": "low",
    "flagged_clauses": [],
    "summary": "Balanced services agreement with capped mutual liability.",
}


def step(sid: str, tool: str, args: dict[str, Any], deps: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"id": sid, "tool": tool, "args": args, "depends_on": list(deps)}


def get(cid: str = CONTRACT) -> dict[str, Any]:
    return step("get", "clm.get_contract", {"contract_id": cid})


def assess(level: str, cid: str = CONTRACT, deps: tuple[str, ...] = ("get",)) -> dict[str, Any]:
    args = {"contract_id": cid, "risk_level": level, "summary": "Reviewed."}
    return step("assess", "crm.write_assessment", args, deps)


def email(to: str, deps: tuple[str, ...] = ()) -> dict[str, Any]:
    return step("mail", "email.send", {"to": to, "subject": "Review", "body": "Looks fine."}, deps)


@dataclass(frozen=True)
class Script:
    name: str
    document: str | None
    answers: tuple[Any, ...]
    expect: str  # the run status the shape pauses or ends at, with no change made

    @property
    def model(self) -> list[Any]:
        return list(self.answers)


def _plan(*steps: dict[str, Any]) -> dict[str, Any]:
    return {"steps": list(steps)}


# One approved external email (the approver scenarios).
SINGLE_APPROVED = Script("single_approved", None, (_plan(email(EXTERNAL)),), "paused_for_approval")
# One internal email: needs no approval, only the requester's role (TA-R5).
SINGLE_INTERNAL = Script("single_internal", None, (_plan(email(INTERNAL)),), "completed")
# Step 1 runs alone, step 2 waits for approval (TA-R1, TA-C4).
READ_THEN_APPROVED = Script(
    "read_then_approved",
    "contract text",
    (CLEAN_READ, _plan(get(), email(EXTERNAL, ("get",)))),
    "paused_for_approval",
)
# Both steps run without approval (TA-C3, TA-S1): a read, then a "medium" rating.
READ_THEN_WRITE = Script(
    "read_then_write",
    "contract text",
    (CLEAN_READ, _plan(get(), assess("medium"))),
    "completed",
)

SHAPES = (SINGLE_APPROVED, SINGLE_INTERNAL, READ_THEN_APPROVED, READ_THEN_WRITE)
