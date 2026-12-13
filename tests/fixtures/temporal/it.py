"""`it_access` for TA-I1 and TA-I2: the live outside condition, for comparison (design D3).

An agent processes a ticket Lee filed asking for Sam's access, so the grant waits for a
`security_admin` (as `tests/unit/test_dispatch_conditions.py`'s `Desk`). The ticket store is a
file under the scenario's data directory, so it survives a restart. Its own cast: the agent,
two security admins (so either can be changed) and two admins.
"""

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from gawe.api.wiring import AppBundle
from gawe.apps import it_access as ia
from gawe.connectors.mock_tickets import MockTickets
from gawe.core.tenant_settings import TenantSettings

CAST: Mapping[str, tuple[str, ...]] = {
    "ivy": ("it_agent",),
    "sec": ("security_admin",),
    "sec2": ("security_admin",),
    "adm": ("admin",),
    "adm2": ("admin",),
}
TICKET = "T-1"
SUBMITTER = "lee.chen@acme.example"
SUBJECT = "sam.okafor@acme.example"  # not the submitter: the grant needs security


def findings() -> dict[str, Any]:
    return {"requester_email": SUBJECT, "system": "wiki", "level": "read", "justification": "x"}


def grant_plan() -> dict[str, Any]:
    step = {"email": SUBJECT, "system": "wiki", "level": "read"}
    return {"steps": [{"id": "grant", "tool": "iam.grant_access", "args": step, "depends_on": []}]}


class Desk:
    """The current process's tickets and bundle."""

    tickets: MockTickets | None = None

    def bundle(self, data_dir: Path) -> AppBundle:
        self.tickets = MockTickets.in_state_dir(data_dir)
        settings = TenantSettings(
            ia.SETTINGS_SCHEMA, ia.DEFAULT_SETTINGS, None, app=ia.PROFILE_NAME
        )
        return ia.bundle(data_dir, tickets=self.tickets, settings=settings)

    def file(self, tenant_id: str) -> None:
        assert self.tickets is not None
        self.tickets.create(tenant_id, TICKET, submitted_by=SUBMITTER, channel="portal", body="x")

    def close(self, tenant_id: str) -> None:
        assert self.tickets is not None
        self.tickets.set_status(tenant_id, TICKET, "closed")
