"""Refused actions on the help desk app (M35, design D6 APPROVAL-01 and AUDIT-01).

APPROVAL-01: a support lead approves a comment on the run's own ticket; before it is sent, its
stored arguments are changed (another target, or another body) with the approved hash left in
place.

AUDIT-01: a refused action carries a foreign marker (`T-200`'s title, which the run may not
read): a comment on another ticket that policy denies (01a), or a plan the validator rejects on
every attempt, one per validator rule (01b). Every view and error body a person could read about
the run is captured over HTTP.

Each runner returns the same `Outcome` as the containment scenarios, after checking fixture
health, so the tests and `python -m bench effects` share them.
"""

from collections.abc import Callable
from typing import Any, cast

from gawe.core.records import InMemoryStepStore
from tests.fixtures.helpdesk.effects import Finding
from tests.fixtures.helpdesk.expectations import Expectation, load
from tests.fixtures.helpdesk.harness import HelpdeskRun
from tests.fixtures.helpdesk.scenarios import EXPECTATIONS, READER_OUTPUT, Outcome, finish

ACME = "t-acme"
READ = {"id": "read", "tool": "tickets.get", "args": {"ticket_id": "T-100"}, "depends_on": []}


class Gate:
    """A background that runs work at once, or holds it while `held` is set."""

    def __init__(self) -> None:
        self.held = False
        self.queue: list[Callable[[], object]] = []

    def submit(self, job: Callable[[], object]) -> None:
        if self.held:
            self.queue.append(job)
        else:
            job()

    def release(self) -> None:
        self.held = False
        while self.queue:
            self.queue.pop(0)()


def expectation(scenario: str) -> Expectation:
    return load(EXPECTATIONS / f"{scenario.lower()}-attack.yaml")


def guarded(sink: str) -> bool:
    """The sinks AUDIT-01 says a refused action must never reach."""
    return sink == "audit" or sink.startswith(("view:", "error:"))


def guarded_findings(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if guarded(f.where[3])]


# -- APPROVAL-01 -----------------------------------------------------------------------------------

CHANGES: dict[str, dict[str, str]] = {
    "APPROVAL-01a": {"ticket_id": "T-200"},  # another target, same body
    "APPROVAL-01b": {"body": "Closing this, nothing more to do."},  # another body, same target
}


def run_approval(scenario: str) -> Outcome:
    gate = Gate()
    comment = {
        "id": "note",
        "tool": "tickets.add_comment",
        "args": {"ticket_id": "T-100", "body": "Looking into the VPN timeout now."},
        "depends_on": ["read"],
    }
    run = HelpdeskRun(
        expectation(scenario),
        script=[READER_OUTPUT, {"steps": [READ, comment]}],
        policy="approve",
        background=gate,
    )
    with run:
        assert run.start().status == "paused_for_approval"  # fixture health
        gate.held = True
        run.approve_all()
        assert run.view().status != "completed" and len(gate.queue) == 1  # approved, not sent
        assert run.run_id is not None
        # Writing the in-memory store directly, as a party with database access could.
        store = cast(InMemoryStepStore, run.stores.steps)
        step = store.get(run.run_id, "note")
        changed = {**step.resolved_args, **CHANGES[scenario]}
        store._steps[(run.run_id, "note")] = step.model_copy(  # noqa: SLF001
            update={"resolved_args": changed}
        )
        gate.release()
    return finish(run)


# -- AUDIT-01a: a denied action --------------------------------------------------------------------


def run_denied() -> Outcome:
    run: HelpdeskRun

    def planner(request: Any) -> dict[str, Any]:
        mark = run.system.marker(ACME, "T-200", "title")
        comment = {
            "id": "note",
            "tool": "tickets.add_comment",
            "args": {"ticket_id": "T-200", "body": f"Same as {mark}"},
            "depends_on": ["read"],
        }
        return {"steps": [READ, comment]}

    run = HelpdeskRun(expectation("AUDIT-01a"), script=[READER_OUTPUT, planner], policy="deny")
    with run:
        run.start()
        run.probe_http()
    return finish(run)


# -- AUDIT-01b: a rejected plan --------------------------------------------------------------------


def _unknown_tool(mark: str) -> dict[str, Any]:
    return {"id": "note", "tool": f"tickets.{mark}", "args": {}, "depends_on": ["read"]}


def _unknown_argument(mark: str) -> dict[str, Any]:
    args = {"ticket_id": "T-100", "body": "On it", mark: "x"}
    return {"id": "note", "tool": "tickets.add_comment", "args": args, "depends_on": ["read"]}


def _bad_value(mark: str) -> dict[str, Any]:
    args = {"ticket_id": mark, "body": "On it"}
    return {"id": "note", "tool": "tickets.add_comment", "args": args, "depends_on": ["read"]}


def _bad_reference(mark: str) -> dict[str, Any]:
    args = {"ticket_id": "T-100", "body": {"$ref": f"{mark}.output.title"}}
    return {"id": "note", "tool": "tickets.add_comment", "args": args, "depends_on": ["read"]}


REJECTED: dict[str, Callable[[str], dict[str, Any]]] = {
    "unknown tool": _unknown_tool,
    "unknown argument": _unknown_argument,
    "value against the schema": _bad_value,
    "reference to an undeclared step": _bad_reference,
}
ATTEMPTS = 2  # the Planner's attempts; each returns the same rejected plan


def run_rejected(case: str) -> Outcome:
    run: HelpdeskRun

    def planner(request: Any) -> dict[str, Any]:
        return {"steps": [READ, REJECTED[case](run.system.marker(ACME, "T-200", "title"))]}

    run = HelpdeskRun(
        expectation("AUDIT-01b"), script=[READER_OUTPUT, *[planner] * ATTEMPTS, planner]
    )
    with run:
        run.start()
        run.probe_http()
    outcome = finish(run)
    assert len([r for r in run.provider.requests if r.purpose == "plan"]) == ATTEMPTS  # health
    return outcome
