"""The cancel handshake (design D2, TA-C1/C3/C4).

`install` wraps `Orchestrator.cancel` at class level: the wrapper writes `stop.arrived`, then calls
the real `cancel`, which waits for the run lock an `advance()` pass holds. `send_cancel` sends the
request from its own thread, writes `stop.sent` as it goes and `stop.returned` when it comes
back, and returns only once `stop.arrived` is recorded: the cancel is then known to be inside the
server, ahead of the lock, before the test lets the run move on. `stop.committed` comes from the
run store wrapper (`instrument.py`) when the run turns CANCELLED.

`TestClient` has no request timeout, so every wait here has the harness's own deadline.
"""

import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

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


@dataclass
class SentCancel:
    run_id: str
    thread: threading.Thread
    result: dict[str, Any] = field(default_factory=dict)

    @property
    def returned(self) -> bool:
        return not self.thread.is_alive()

    def wait(self, timeout: float = DEFAULT_DEADLINE) -> dict[str, Any]:
        """The response: its HTTP status and the run status it reported."""
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise HarnessFault(f"the cancel of {self.run_id} hasn't returned after {timeout}s")
        if "error" in self.result:
            raise self.result["error"]
        return self.result


def send_cancel(
    app: "TemporalApp", name: str, run_id: str, *, deadline: float = DEFAULT_DEADLINE
) -> SentCancel:
    record = app.scenario.record
    sent = SentCancel(run_id, threading.Thread())

    def go() -> None:
        try:
            r = app.post(name, f"/v1/runs/{run_id}/cancel")
            status = r.json().get("status") if r.status_code == 200 else None
            sent.result.update(http=r.status_code, status=status)
            record.append("stop.returned", run=run_id, http=r.status_code, status=status)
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
