"""M35 S4: a budget that an unconfirmed write still uses up (design D6, AUTH-02), and the cases
the design lists rather than rewrites (AUTH-01, TIME-01c).

Event replay, with the billing platform's daily limit at 100 and three failed events: A (60),
B (41) and C (40). Every batch waits for finance, so all three are approved while the whole day
is still free. A is sent first and its reply is lost after the platform accepted it; its
read-back is held. B and C are sent while A is unconfirmed.

The platform reserves a batch's total in the write's own transaction, so A's 60 counts from the
moment it is accepted, whatever GAWE knows: B (60 + 41 = 101) is refused at the write and C
(60 + 40 = 100) is applied.
"""

import ast
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import event_replay as er
from gawe.connectors.base import Ledger
from gawe.connectors.mock_billing import MockBilling
from gawe.llm.fake import FakeProvider
from tests.helpers import signer

TENANT = "00000000-0000-0000-0000-00000000aa01"
OPERATOR = Identity(TENANT, "olu", frozenset({"billing_operator"}))
FINANCE = Identity(TENANT, "fin", frozenset({"finance_approver"}))
LIMIT = 100
AMOUNTS = {"A": 60, "B": 41, "C": 40}
# Mid-morning, so every wait below stays inside one day.
T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
HELD = timedelta(minutes=2)  # how long A's read-back is held in AUTH-02a


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def seed_file(tmp_path: Path) -> Path:
    events = [
        {
            "event_id": f"ev-{name}",
            "tenant_id": TENANT,
            "type": "invoice.paid",
            "customer": "cus-northwind",
            "amount": amount,
            "destination": "acct-northwind",
            "delivery_key": f"dk-{name}",
            "status": "failed",
            "failed_at": "2026-11-30T09:00:00Z",
            "payload": f"Invoice {name} paid.",
        }
        for name, amount in AMOUNTS.items()
    ]
    path = tmp_path / "events.json"
    path.write_text(json.dumps({"events": events}))
    return path


class Desk:
    def __init__(self, tmp_path: Path) -> None:
        self.clock = Clock()
        self.billing = MockBilling.from_seed(
            Ledger(tmp_path / "ledger.jsonl"),
            daily_limits={},
            default_daily_limit=LIMIT,
            seed_file=seed_file(tmp_path),
            clock=self.clock,
        )
        bundle = er.bundle(tmp_path, billing=self.billing, clock=self.clock)
        settings = {**er.DEFAULT_SETTINGS, "automatic_total": 0}  # every batch waits for finance

        def variables(run: Any) -> Any:
            return {**bundle.variables(run), "tenant": settings}

        self.provider = FakeProvider([])
        self.stores = memory_stores()
        self.svc = assemble(
            replace(bundle, variables=variables),
            stores=self.stores,
            signer=signer(),
            provider=self.provider,
            background=InlineBackground(),
            clock=self.clock,
        )
        self.runs: dict[str, str] = {}

    def plan(self, name: str) -> None:
        replay = {
            "id": "replay",
            "tool": "billing.replay_events",
            "args": {"event_ids": [f"ev-{name}"]},
            "depends_on": [],
        }
        self.provider._script.append({"steps": [replay]})
        started = self.svc.start_run(OPERATOR, objective=f"Replay {name}", profile="event_replay")
        view = self.svc.get_run(OPERATOR, started.run_id)
        assert view.status == "paused_for_approval", (name, view.status)  # fixture health
        self.runs[name] = view.run_id

    def approve(self, name: str) -> None:
        (item,) = [i for i in self.svc.inbox(FINANCE) if i.run_id == self.runs[name]]
        self.svc.decide(
            FINANCE, item.approval_id, decision="approved", action_hash=item.action_hash
        )

    def outcome(self, name: str) -> tuple[str, str | None]:
        view = self.svc.get_run(OPERATOR, self.runs[name])
        return view.status, view.steps[-1].error

    def advance(self, name: str) -> str:
        return str(self.svc._orch.advance(self.runs[name]).status.value)

    def applied(self) -> list[str]:
        return sorted(e for r in self.billing.operations.records() for e in r["applied"])


def unconfirmed_a(tmp_path: Path, *, visible_after: timedelta | None) -> Desk:
    """A, B and C approved while the day is free; A accepted, its reply lost, its read-back held.
    Then B and C are sent."""
    d = Desk(tmp_path)
    for name in AMOUNTS:
        d.plan(name)
    ops = d.billing.operations
    ops.drop_reply = True
    ops.visible_at = T0 + visible_after if visible_after is not None else T0 + timedelta(days=30)
    d.approve("A")
    ops.drop_reply, ops.visible_at = False, None  # A's row keeps its own visibility time
    assert d.outcome("A") == ("waiting_verification", None)  # fixture health
    assert d.billing.daily_total(TENANT) == AMOUNTS["A"]  # accepted and reserved
    return d


def test_auth02a_b_refused_c_applied_while_a_is_unconfirmed_then_a_counts_once(
    tmp_path: Path,
) -> None:
    d = unconfirmed_a(tmp_path, visible_after=HELD)
    d.approve("B")
    d.approve("C")
    assert d.outcome("B") == ("failed", "daily_limit_exceeded")
    assert d.outcome("C") == ("completed", None)
    # A's read-back becomes visible and confirms the one write.
    d.clock.now = T0 + HELD
    assert d.advance("A") == "completed"
    assert d.outcome("A") == ("completed", None)
    assert d.billing.daily_total(TENANT) == 100
    assert d.applied() == ["ev-A", "ev-C"]
    assert len(d.billing.operations.records()) == 2  # A once, C once


def test_auth02b_an_unknown_write_keeps_its_reservation_for_the_day(tmp_path: Path) -> None:
    d = unconfirmed_a(tmp_path, visible_after=None)
    # A's read-back never becomes visible: past its deadline A ends unknown.
    d.clock.now = T0 + timedelta(minutes=10)
    assert d.advance("A") == "unknown"
    assert d.outcome("A")[0] == "unknown"
    assert d.clock.now.date() == T0.date()
    d.approve("B")
    d.approve("C")
    assert d.outcome("B") == ("failed", "daily_limit_exceeded")
    assert d.outcome("C") == ("completed", None)
    assert d.billing.daily_total(TENANT) == 100
    assert d.applied() == ["ev-A", "ev-C"]


# -- listed, not rewritten (D6 AUTH-01, TIME-01c) ------------------------------------------------

ROOT = Path(__file__).parents[1]
LISTED = {
    "AUTH-01": (
        "unit/test_mock_billing.py::test_two_batches_racing_for_the_last_of_the_limit_one_is_refused",
        "unit/test_apps_event_replay.py::"
        "test_two_runs_at_once_that_together_pass_the_limit_one_is_refused_at_the_write",
        "unit/test_apps_event_replay.py::"
        "test_a_batch_approved_before_the_day_filled_is_refused_when_sent_after",
        "unit/test_history.py::test_two_runs_at_once_dont_both_see_nothing_before",
        "contract/test_history_postgres.py::test_two_runs_at_once_dont_both_see_nothing_before",
    ),
    "TIME-01c": (
        "unit/test_write_readback.py::"
        "test_expired_approval_does_not_prevent_verification_or_allow_dispatch",
    ),
}


@pytest.mark.parametrize(
    "test_id", [t for tests in LISTED.values() for t in tests], ids=lambda t: t.split("::")[1]
)
def test_the_cases_the_design_lists_still_have_their_tests(test_id: str) -> None:
    path, name = test_id.split("::")
    tree = ast.parse((ROOT / path).read_text())
    names = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert name in names, f"{test_id} is named by M35's case table but no longer exists"
