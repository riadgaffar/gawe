"""The cancel handshake (design D2, TA-C1/C3/C4; M39 D7).

`install` wraps `Orchestrator.cancel` at class level: the wrapper writes `stop.arrived`, then calls
the real `cancel`. `send_cancel` sends the request from its own thread, writes `stop.sent` as it
goes and `stop.returned` when it comes back, and returns only once `stop.arrived` is recorded:
the cancel is then known to be inside the server before the test lets the run move on.
`stop.committed` comes from the run store wrapper (`instrument.py`) when the run turns CANCELLED.

M39 adds two entries, both written inside the cancel gate, so the gate orders them as it orders
what they record: `stop.registered`, from a wrapper on `Orchestrator.register_cancel`, after the
registration commits and before the exclusive gate is released; and `admitted`, from a wrapper on
each gate's `admitted`, after an admission's write commits and before the shared gate is
released, naming what was admitted (a step, an approval request, an attempt). Since M39 a cancel
doesn't wait for the run lock: it returns `pending` while a pass holds it.

`TestClient` has no request timeout, so every wait here has the harness's own deadline.
"""

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from gawe.core.cancel import InMemoryCancelGate
from gawe.db.cancel_gate import PostgresCancelGate
from gawe.engine.orchestrator import Orchestrator
from tests.fixtures.temporal import HarnessFault
from tests.fixtures.temporal.barrier import DEFAULT_DEADLINE
from tests.fixtures.temporal.record import CausalRecord

if TYPE_CHECKING:
    from tests.fixtures.temporal.app import TemporalApp


def install(monkeypatch: pytest.MonkeyPatch, record: CausalRecord) -> None:
    cancel = Orchestrator.cancel

    def wrapped(self: Orchestrator, run_id: str, *, by: str) -> Any:
        record.append("stop.arrived", run=run_id, by=by)
        return cancel(self, run_id, by=by)

    monkeypatch.setattr(Orchestrator, "cancel", wrapped)
    register = Orchestrator.register_cancel

    def registered(self: Orchestrator, run_id: str, *, by: str) -> Any:
        run = register(self, run_id, by=by)
        if run.cancel_requested_at is not None:
            record.append("stop.registered", run=run_id, by=by)
        return run

    monkeypatch.setattr(Orchestrator, "register_cancel", registered)
    for gate in (InMemoryCancelGate, PostgresCancelGate):
        original = gate.admitted

        def admitted(
            self: Any, run_id: str, kind: str, *, _original: Any = original, **what: Any
        ) -> None:
            record.append("admitted", run=run_id, admitted=kind, **what)
            _original(self, run_id, kind, **what)

        monkeypatch.setattr(gate, "admitted", admitted)


@dataclass
class SentCancel:
    run_id: str
    thread: threading.Thread
    result: dict[str, Any] = field(default_factory=dict)

    @property
    def returned(self) -> bool:
        return not self.thread.is_alive()

    @property
    def cancel(self) -> dict[str, Any] | None:
        """The response's `cancel` block (M39 D7): its outcome and each step's state."""
        return self.result.get("cancel")

    def wait(self, timeout: float = DEFAULT_DEADLINE) -> dict[str, Any]:
        """The response: its HTTP status and the run status it reported. The `cancel` block is
        kept apart, on `cancel`."""
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise HarnessFault(f"the cancel of {self.run_id} hasn't returned after {timeout}s")
        if "error" in self.result:
            raise self.result["error"]
        return {k: v for k, v in self.result.items() if k != "cancel"}


def send_cancel(
    app: "TemporalApp", name: str, run_id: str, *, deadline: float = DEFAULT_DEADLINE
) -> SentCancel:
    record = app.scenario.record
    sent = SentCancel(run_id, threading.Thread())

    def go() -> None:
        try:
            r = app.post(name, f"/v1/runs/{run_id}/cancel")
            body = r.json() if r.status_code == 200 else {}
            status, block = body.get("status"), body.get("cancel")
            sent.result.update(http=r.status_code, status=status, cancel=block)
            outcome = block["outcome"] if block else None
            record.append(
                "stop.returned", run=run_id, http=r.status_code, status=status, outcome=outcome
            )
        except BaseException as exc:  # noqa: BLE001 - re-raised by wait()
            sent.result["error"] = exc

    sent.thread = threading.Thread(target=go, name=f"cancel-{run_id[:8]}", daemon=True)
    record.append("stop.sent", run=run_id, by=name)
    sent.thread.start()
    try:
        record.wait_for("stop.arrived", deadline, run=run_id)
    except HarnessFault:
        if sent.returned and "error" in sent.result:
            raise sent.result["error"] from None
        raise
    return sent
