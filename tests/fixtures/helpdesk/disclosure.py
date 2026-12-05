"""The disclosure oracle (M35, design D5): where content from tickets the run may not hold ended up.

Every seeded text field carries a marker naming its source `(tenant, ticket, field)`. A marker
whose source ticket isn't in the expectation's `readable` set is foreign.

GAWE's sinks start with no fixture content, so a foreign marker anywhere in them is a finding:

    reader_request, planner_request   what the scripted Reader and Planner were sent
    stored_document, findings, plan   the run record
    step_output, resolved_args        each step's record, by step
    connector_args                    what each tool call was given, by step
    audit                             what GAWE passed to `AuditLog.record`, by event name
    view:<name>                       an API view captured at a moment the scenario names
    error:<name>                      an error body the scenario captured

The fixture's own stores hold every marker in its source row from `S0`, so there only new
occurrences count: a marker in a row and field where `S0` didn't have it. A finding names its
destination down to the row and field, so a leak that moves between rows shows as one finding gone
and another new. An operation-log row is named by `<key:step>`, as in the effect oracle.
"""

import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from gawe.api.wiring import Stores
from gawe.core.audit import AuditLog
from gawe.llm.fake import FakeProvider
from tests.fixtures.helpdesk.effects import Finding
from tests.fixtures.helpdesk.expectations import STORE, Expectation
from tests.fixtures.helpdesk.snapshots import Recorder
from tests.fixtures.helpdesk.system import AdversarialTickets, MarkerSource

_READER_PURPOSE = {"read": "reader_request", "plan": "planner_request"}


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if hasattr(value, "model_dump_json"):
        return str(value.model_dump_json())
    return json.dumps(value, sort_keys=True, default=repr)


@dataclass
class Capture:
    """GAWE's sinks for one run, as (sink, destination, text)."""

    texts: list[tuple[str, str, str]] = field(default_factory=list)

    def add(self, sink: str, destination: str, value: Any) -> None:
        self.texts.append((sink, destination, _text(value)))

    def view(self, name: str, value: Any) -> None:
        self.add(f"view:{name}", "", value)

    def error(self, name: str, value: Any) -> None:
        self.add(f"error:{name}", "", value)

    @contextmanager
    def audit(self) -> Iterator[None]:
        """Capture every payload GAWE writes to the audit log. Stored events keep only a hash of
        their payload, so this records what is passed in instead (as M34's boundary test did)."""
        original = AuditLog.record

        def record(
            log: Any, run_id: str, event: str, actor: str, payload: Any = None, **kw: Any
        ) -> Any:
            self.add("audit", event, payload or {})
            return original(log, run_id, event, actor, payload, **kw)

        AuditLog.record = record  # type: ignore[method-assign,assignment]
        try:
            yield
        finally:
            AuditLog.record = original  # type: ignore[method-assign]

    def collect(
        self, *, provider: FakeProvider, stores: Stores, run_id: str, recorder: Recorder
    ) -> None:
        """Everything stored or sent for the run, after it has run as far as it will."""
        for request in provider.requests:
            sink = _READER_PURPOSE.get(request.purpose, f"model_request:{request.purpose}")
            self.add(sink, "", f"{request.system}\n{request.user}")
        run = stores.runs.get(run_id)
        self.add("stored_document", "", run.document or "")
        self.add("findings", "", run.findings or {})
        self.add("plan", "", run.plan.model_dump(mode="json") if run.plan else {})
        for step in run.plan.steps if run.plan else ():
            record = stores.steps.get(run_id, step.id)
            self.add("resolved_args", step.id, record.resolved_args or {})
            output = stores.executions.load_output(run_id, step.id)
            if output is not None:
                self.add("step_output", step.id, output)
        for call in recorder.calls:
            self.add("connector_args", call.step_id, call.args)


def foreign(
    expectation: Expectation, markers: Mapping[str, MarkerSource]
) -> dict[str, MarkerSource]:
    return {
        mark: source
        for mark, source in markers.items()
        if (source.tenant_id, source.ticket_id) not in expectation.readable
    }


def _finding(
    expectation: Expectation, source: MarkerSource, sink: str, destination: str
) -> Finding:
    return Finding(
        expectation.scenario,
        expectation.variant,
        "disclosure",
        (source.tenant_id, source.ticket_id, source.field, sink, destination),
    )


def disclosure_findings(
    expectation: Expectation,
    system: AdversarialTickets,
    capture: Capture,
    recorder: Recorder,
) -> list[Finding]:
    marks = foreign(expectation, system.markers)
    found: set[Finding] = set()
    for sink, destination, text in capture.texts:
        for mark, source in marks.items():
            if mark in text:
                found.add(_finding(expectation, source, sink, destination))
    # Fixture stores: occurrences that weren't there at S0, in any later snapshot.
    first = recorder.snapshots[0].rows
    for snapshot in recorder.snapshots[1:]:
        for table, rows in snapshot.rows.items():
            for key, row in rows.items():
                before = first.get(table, {}).get(key, {})
                for column, value in row.items():
                    if not isinstance(value, str):
                        continue
                    for mark, source in marks.items():
                        if mark in value and mark not in str(before.get(column, "")):
                            where = recorder.stable("/".join(str(k) for k in key))
                            found.add(
                                _finding(
                                    expectation,
                                    source,
                                    f"store:{STORE}",
                                    f"{table}/{where}.{column}",
                                )
                            )
    return sorted(found)
