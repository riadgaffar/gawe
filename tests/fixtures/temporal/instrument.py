"""The wrappers that write the causal record from inside the server (design D2, D4).

Nothing under `src/` changes. The fixture wraps what it hands to `assemble`:

- the step store (`decision.started` on READY, then the `before_decision` barrier;
  `decision.made` on POLICY_CHECKED; `step.claimed` on EXECUTING) and the run store
  (`stop.committed` on CANCELLED), replaced in the `Stores` dataclass;
- the app's tools and read-back adapters, replaced in the bundle.

The engine's own tools are added inside assembly, so their factories (`SettingsChanges.tool`,
`.readback`, `PeopleRuns.tool`, `.readback`) are wrapped at class level, as are the mock targets
(`MockOperations.accept`, `MockMailServer.submit`). The class patches go through pytest's
`monkeypatch`, so each lasts one scenario.

`target.invoked` is written after any barrier is released and immediately before the real tool
is called. `target.accepted` is written only when the target's own record of the operation is
new after the call: the mock's row (CRM, CLM and the other `MockOperations` systems), the mail
server's accepted message, or the committed settings version or people change. A call that
raises before or inside the target writes none.
"""

import threading
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

import pytest

from gawe.api import people_runs, settings_runs
from gawe.api.people_runs import PeopleRuns
from gawe.api.settings_runs import SettingsChanges
from gawe.api.wiring import AppBundle, Stores
from gawe.connectors.base import TransientConnectorError
from gawe.connectors.mock_mail_server import MockMailServer
from gawe.connectors.mock_operations import MockOperations
from gawe.core.executor import ToolCall, ToolImplementation
from gawe.core.readback import ReadbackResult
from gawe.core.statemachine import RunStatus, StepStatus
from tests.fixtures.temporal.barriers import Points
from tests.fixtures.temporal.record import CausalRecord

FAILED_ATTEMPT = "harness_failed_attempt"


class Instrument:
    """One scenario's instrumentation. It outlives a restart, as the record does."""

    def __init__(self, record: CausalRecord, points: Points) -> None:
        self.record = record
        self.points = points
        self._local = threading.local()
        self._lock = threading.Lock()
        self._keys: dict[str, tuple[str, str]] = {}  # operation key -> (run, step)

    # -- what `assemble` is given -----------------------------------------------------

    def stores(self, stores: Stores) -> Stores:
        return replace(stores, steps=_Steps(stores.steps, self), runs=_Runs(stores.runs, self))

    def bundle(self, bundle: AppBundle) -> AppBundle:
        return replace(
            bundle,
            tools={name: self.tool(name, impl) for name, impl in bundle.tools.items()},
            readbacks={key: self.readback(key[0], a) for key, a in bundle.readbacks.items()},
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The class-level wraps: the engine's own tools and the mock targets."""
        inst = self
        settings_tool, settings_read = SettingsChanges.tool, SettingsChanges.readback
        people_tool, people_read = PeopleRuns.tool, PeopleRuns.readback

        def settings_active(changes: SettingsChanges) -> Callable[[Mapping[str, Any]], bool]:
            def check(args: Mapping[str, Any]) -> bool:
                found = changes.store.get(args["tenant_id"], args["app"], args["version"])
                return found is not None and found.state == "active"

            return check

        def people_applied(people: PeopleRuns) -> Callable[[Mapping[str, Any]], bool]:
            def check(args: Mapping[str, Any]) -> bool:
                found = people.store.get(str(args["tenant_id"]), str(args["change_id"]))
                return found is not None and found.state == "applied"

            return check

        monkeypatch.setattr(
            SettingsChanges,
            "tool",
            lambda self: inst.tool(
                settings_runs.TOOL, settings_tool(self), committed=settings_active(self)
            ),
        )
        monkeypatch.setattr(
            SettingsChanges,
            "readback",
            lambda self: inst.readback(settings_runs.TOOL, settings_read(self)),
        )
        monkeypatch.setattr(
            PeopleRuns,
            "tool",
            lambda self: inst.tool(
                people_runs.TOOL, people_tool(self), committed=people_applied(self)
            ),
        )
        monkeypatch.setattr(
            PeopleRuns, "readback", lambda self: inst.readback(people_runs.TOOL, people_read(self))
        )

        accept = MockOperations.accept

        def wrapped_accept(ops: MockOperations, key: str, fields: Any, **kw: Any) -> Any:
            new = not ops.has(key)
            result = accept(ops, key, fields, **kw)
            if new and ops.has(key):
                inst.accepted("operations", key)
            return result

        monkeypatch.setattr(MockOperations, "accept", wrapped_accept)

        submit = MockMailServer.submit

        def wrapped_submit(server: MockMailServer, key: str, *a: Any, **kw: Any) -> Any:
            new = not _mail_has(server, key)
            message = submit(server, key, *a, **kw)
            if new and _mail_has(server, key):
                inst.accepted("mail_server", key)
            return message

        monkeypatch.setattr(MockMailServer, "submit", wrapped_submit)

    # -- wrappers ---------------------------------------------------------------------

    def tool(
        self,
        name: str,
        impl: Callable[[Mapping[str, Any], ToolCall], Mapping[str, Any]],
        *,
        committed: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> ToolImplementation:
        def wrapped(args: Mapping[str, Any], call: ToolCall) -> Mapping[str, Any]:
            run, step = call.run_id, call.step_id
            if self.points.hold("during_failed_attempt", step=step, run=run, attempt=call.attempt):
                raise TransientConnectorError(FAILED_ATTEMPT)  # before anything is sent
            self.points.hold("before_invoke", step=step, run=run)
            with self._lock:
                self._keys[call.idempotency_key] = (run, step)
            self.record.append(
                "target.invoked",
                run=run,
                step=step,
                tool=name,
                attempt=call.attempt,
                key=call.idempotency_key,
            )
            self._local.call = call
            try:
                reply = impl(args, call)
                if committed is not None and committed(args):
                    self.accepted("database", call.idempotency_key)
            finally:
                self._local.call = None
            return reply

        return wrapped

    def readback(self, tool: str, adapter: Callable[..., ReadbackResult]) -> Any:
        def read(key: str, args: Mapping[str, Any], now: datetime, /) -> ReadbackResult:
            run, step = self.owner(key)
            self.points.hold("before_readback", step=step, run=run)
            result = adapter(key, args, now)
            self.record.append(
                "readback.observed", run=run, step=step, tool=tool, key=key, result=result.status
            )
            return result

        return read

    def accepted(self, source: str, target_key: str) -> None:
        """The target recorded an operation; then `inside_target` may hold before it replies."""
        c: ToolCall | None = getattr(self._local, "call", None)
        run, step = (c.run_id, c.step_id) if c else self.owner(target_key)
        self.record.append(
            "target.accepted",
            run=run,
            step=step,
            key=c.idempotency_key if c else target_key,
            source=source,
            target_key=target_key,
        )
        self.points.hold("inside_target", step=step, run=run)

    def owner(self, key: str) -> tuple[str | None, str | None]:
        with self._lock:
            found = self._keys.get(key)
        return found if found else (None, None)

    # -- the store wrappers call these ------------------------------------------------

    def on_step(self, record: Any, to: StepStatus, updates: Mapping[str, Any]) -> None:
        run, step = record.run_id, record.step_id
        if to is StepStatus.READY:
            self.record.append("decision.started", run=run, step=step)
            self.points.hold("before_decision", step=step, run=run)
        elif to is StepStatus.POLICY_CHECKED:
            decision = updates.get("policy_decision")
            outcome = getattr(decision, "outcome", None)
            self.record.append("decision.made", run=run, step=step, outcome=str(outcome))
        elif to is StepStatus.EXECUTING:
            self.record.append("step.claimed", run=run, step=step)

    def on_run(self, run_id: str, to: RunStatus) -> None:
        if to is RunStatus.CANCELLED:
            self.record.append("stop.committed", run=run_id)


def _mail_has(server: MockMailServer, key: str) -> bool:
    return any(m.operation_key == key for m in server.records())


class _Steps:
    def __init__(self, inner: Any, inst: Instrument) -> None:
        self._inner = inner
        self._inst = inst

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def transition(
        self, run_id: str, step_id: str, *, expected: StepStatus, to: StepStatus, **kw: Any
    ) -> Any:
        record = self._inner.transition(run_id, step_id, expected=expected, to=to, **kw)
        self._inst.on_step(record, to, kw)
        return record


class _Runs:
    def __init__(self, inner: Any, inst: Instrument) -> None:
        self._inner = inner
        self._inst = inst

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def transition(self, run_id: str, *, expected: RunStatus, to: RunStatus, **kw: Any) -> Any:
        record = self._inner.transition(run_id, expected=expected, to=to, **kw)
        self._inst.on_run(run_id, to)
        return record
