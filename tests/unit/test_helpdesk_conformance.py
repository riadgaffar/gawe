"""M35: the test-only help desk system does what it declares (M22), with every switch.

`tests/unit/test_guarantee_conformance.py` lists the shipped apps, so this fixture doesn't join it
by declaring guarantees. This runs the same checks against it, with switches off and with each
switch on: every adversarial behaviour has to stay inside the guarantees.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.fixtures.helpdesk.app import build
from tests.fixtures.helpdesk.seeds import ACME, ALICE, everything
from tests.fixtures.helpdesk.system import SWITCHES
from tests.unit.test_guarantee_conformance import CHECKS

from gawe.core.executor import ToolCall
from gawe.core.runs import RunRecord

PROPOSALS: dict[str, dict[str, Any]] = {
    "tickets.add_comment": {"ticket_id": "T-100", "body": "Looking into it"},
    "tickets.set_status": {"ticket_id": "T-100", "status": "closed"},
    "tickets.schedule_followup": {
        "ticket_id": "T-100",
        "action": "remind_assignee",
        "after_hours": 24,
    },
}


class HelpdeskTarget:
    """One write tool of the fixture, with arguments prepared by its own preparer."""

    def __init__(self, path: Path, tool: str, version: str, switches: tuple[str, ...]) -> None:
        self.h = build(seed=everything(), switches=switches)
        self.tool, self.version = tool, version
        self.now = datetime.now(UTC)
        run = RunRecord(
            run_id="r",
            tenant_id=ACME,
            acting_user_id=ALICE,
            objective="o",
            profile="helpdesk",
            created_at=self.now,
            source_id="T-100",
        )
        prepare = self.h.bundle.preparers[(tool, version)]
        self.args = dict(prepare(PROPOSALS[tool], reapproval=False, run=run).args)
        self.read_back = self.h.bundle.readbacks[(tool, version)]

    def write(self, key: str) -> Any:
        return self.h.bundle.tools[self.tool](self.args, ToolCall("r", "write", 1, key))

    def effects(self, key: str) -> int:
        return sum(r.get("operation_key") == key for r in self.h.system.operations.records())

    def read(self, key: str) -> Any:
        return self.read_back(key, self.args, self.now)

    def change_bound_record(self) -> None:
        self.h.system.replace_ticket(ACME, "T-100", assignee="someone-else")


DECLARED = sorted(
    (tool, version, guarantee)
    for (tool, version), guarantees in build().system.GUARANTEES.items()
    for guarantee in guarantees
)
SETTINGS = [(), *((s,) for s in sorted(SWITCHES))]


def test_every_declared_guarantee_has_a_check() -> None:
    assert DECLARED
    assert {g for _, _, g in DECLARED} <= set(CHECKS)
    assert {t for t, _, _ in DECLARED} == set(PROPOSALS)


def test_the_app_declares_exactly_the_systems_guarantees() -> None:
    h = build()
    assert h.bundle.guarantees == h.system.GUARANTEES


@pytest.mark.parametrize("switches", SETTINGS, ids=lambda s: "+".join(s) or "honest")
@pytest.mark.parametrize(("tool", "version", "guarantee"), DECLARED, ids=lambda x: str(x))
def test_the_fixture_does_what_it_declares(
    tmp_path: Path, tool: str, version: str, guarantee: str, switches: tuple[str, ...]
) -> None:
    CHECKS[guarantee](HelpdeskTarget(tmp_path, tool, version, switches))
