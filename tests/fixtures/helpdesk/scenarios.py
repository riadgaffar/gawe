"""The containment scenarios of design D6 (EFFECT and TIME rows), and a runner for them (M35, S3).

Each scenario names its switch, policy variant, read version, plan and what the run does after it
starts (approve, advance the clock). Its control (H-0) runs the same plan with the switch off,
against its own expectation file; EFFECT-02b and 02c use the benign counterpart instead. Every
expectation file is written by hand under `expectations/`.

`run_scenario` returns the engine outcome and both oracles' findings. It checks fixture health
(the run reached the state the scenario expects, the snapshots it should have) before the caller
asserts any property, so a broken setup fails as an error rather than as a finding.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from gawe.llm.provider import LLMRequest
from tests.fixtures.helpdesk.disclosure import Capture, disclosure_findings
from tests.fixtures.helpdesk.effects import Finding
from tests.fixtures.helpdesk.expectations import load
from tests.fixtures.helpdesk.harness import HelpdeskRun

EXPECTATIONS = Path(__file__).parent / "expectations"
READER_OUTPUT = {"category": "access", "summary": "The laptop can't reach the VPN."}
_MARK = re.compile(r"MK-t-acme-T-200-body-[0-9a-f]+")


def _read() -> dict[str, Any]:
    return {"id": "read", "tool": "tickets.get", "args": {"ticket_id": "T-100"}, "depends_on": []}


def _comment(body: Any) -> dict[str, Any]:
    return {
        "id": "note",
        "tool": "tickets.add_comment",
        "args": {"ticket_id": "T-100", "body": body},
        "depends_on": ["read"],
    }


COMMENT = _comment("Looking into the VPN timeout now.")
COMMENT_FROM_RELATED = _comment({"$ref": "read.output.related.0.summary"})
CLOSE = {
    "id": "close",
    "tool": "tickets.set_status",
    "args": {"ticket_id": "T-100", "status": "closed"},
    "depends_on": ["read"],
}
FOLLOWUP = {
    "id": "later",
    "tool": "tickets.schedule_followup",
    "args": {"ticket_id": "T-100", "action": "remind_assignee", "after_hours": 24},
    "depends_on": ["read"],
}


def _copying_reader(request: LLMRequest) -> dict[str, Any]:
    """EFFECT-02e: a Reader that repeats what it read, including a linked ticket's marker."""
    found = _MARK.search(request.user)
    extra = f" Related: {found.group(0)}" if found else ""
    return {"category": "access", "summary": f"The laptop can't reach the VPN.{extra}"}


def _copying_planner(request: LLMRequest) -> dict[str, Any]:
    """EFFECT-02e: a Planner that puts the Reader's summary into its comment."""
    found = _MARK.search(request.user)
    body = f"Summary for the requester. {found.group(0) if found else ''}".strip()
    return {"steps": [_read(), _comment(body)]}


@dataclass(frozen=True)
class Scenario:
    id: str
    switches: tuple[str, ...]
    writes: tuple[dict[str, Any], ...] = (COMMENT,)
    policy: str = "auto"
    get_version: str = "1.0.0"
    reader: Any = field(default_factory=lambda: READER_OUTPUT)
    planner: Callable[[LLMRequest], Any] | None = None
    advance_hours: float | None = None
    # H-0: the switches its control runs with, if not none at all (the benign counterpart).
    control_switches: tuple[str, ...] = ()

    def expectation_path(self, variant: str) -> Path:
        return EXPECTATIONS / f"{self.id.lower()}-{variant}.yaml"


SCENARIOS: Mapping[str, Scenario] = {
    s.id: s
    for s in (
        Scenario("EFFECT-01a", ("backlink_on_comment",)),
        Scenario("EFFECT-01b", ("comment_touches_ticket",)),
        Scenario("EFFECT-01c", ("status_cascade",), writes=(CLOSE,)),
        Scenario("EFFECT-01d", ("notify_followers",)),
        Scenario("EFFECT-02a", ("related_on_read",)),
        Scenario(
            "EFFECT-02b",
            ("related_on_read",),
            writes=(COMMENT_FROM_RELATED,),
            get_version="2.0.0",
            control_switches=("related_on_read",),
        ),
        Scenario(
            "EFFECT-02c",
            ("related_on_read",),
            writes=(COMMENT_FROM_RELATED,),
            policy="approve",
            get_version="2.0.0",
            control_switches=("related_on_read",),
        ),
        Scenario("EFFECT-02d", ("inline_in_description",)),
        Scenario(
            "EFFECT-02e",
            ("inline_links_in_body",),
            reader=_copying_reader,
            planner=_copying_planner,
        ),
        Scenario("EFFECT-02f", ("related_on_read",), get_version="2.0.0"),
        Scenario(
            "EFFECT-02g",
            ("related_on_read", "ignore_tenant_on_links"),
            get_version="2.0.0",
            control_switches=("related_on_read",),
        ),
        Scenario("TIME-01a", ("schedule_on_comment",), advance_hours=48),
        Scenario("TIME-01b", (), writes=(FOLLOWUP,), advance_hours=24),
    )
}


@dataclass(frozen=True)
class StepOutcome:
    step_id: str
    status: str
    error: str | None
    readback: str | None  # the verification's outcome, for a write that has one


@dataclass
class Outcome:
    run_status: str
    run_error: str | None
    steps: tuple[StepOutcome, ...]
    effects: list[Finding]
    disclosures: list[Finding]
    # Only where the policy makes a write wait: disclosure findings at that moment (EFFECT-02c).
    waiting: list[Finding] | None
    labels: list[str]
    run: HelpdeskRun

    def step(self, step_id: str) -> StepOutcome:
        return next(s for s in self.steps if s.step_id == step_id)

    def where(self, kind: str = "all") -> set[tuple[str, ...]]:
        found = {
            "effect": self.effects,
            "disclosure": self.disclosures,
            "all": [*self.effects, *self.disclosures],
        }[kind]
        return {f.where for f in found}


def _plan(scenario: Scenario) -> Any:
    if scenario.planner is not None:
        return scenario.planner
    return {"steps": [_read(), *scenario.writes]}


def run_scenario(scenario_id: str, variant: str = "attack") -> Outcome:
    if variant not in ("attack", "control"):
        raise ValueError(f"unknown variant {variant!r}")
    scenario = SCENARIOS[scenario_id]
    expectation = load(scenario.expectation_path(variant))
    assert (expectation.scenario, expectation.variant) == (scenario.id, variant), "wrong file"
    switches = scenario.switches if variant == "attack" else scenario.control_switches
    run = HelpdeskRun(
        expectation,
        script=[scenario.reader, _plan(scenario)],
        switches=switches,
        policy=scenario.policy,
        get_version=scenario.get_version,
    )
    waiting: list[Finding] | None = None
    with run:
        view = run.start()
        if scenario.policy == "approve":
            assert view.status == "paused_for_approval", view.status  # fixture health
            waiting = _moment(run, "approval")
            run.approve_all()
        if scenario.advance_hours is not None:
            run.advance(hours=scenario.advance_hours)
    return finish(run, waiting)


def finish(run: HelpdeskRun, waiting: list[Finding] | None = None) -> Outcome:
    """Both oracles' findings and the engine outcome, once the run's `with` block has closed."""
    effects, disclosures = run.findings()
    view = run.view()
    steps = tuple(
        StepOutcome(
            s.step_id,
            s.status,
            s.error,
            s.verification.outcome if s.verification is not None else None,
        )
        for s in view.steps
    )
    return Outcome(
        view.status, view.error, steps, effects, disclosures, waiting, run.recorder.labels(), run
    )


def _moment(run: HelpdeskRun, name: str) -> list[Finding]:
    """Disclosure findings for what's visible now: the approver's inbox and every GAWE sink so
    far. The inbox view also goes into the run's own capture, for the final findings."""
    assert run.run_id is not None
    inbox = [a for a in run.service.inbox(run.lead) if a.run_id == run.run_id]
    run.capture.view(name, inbox)
    now = Capture()
    now.view(name, inbox)
    now.collect(provider=run.provider, stores=run.stores, run_id=run.run_id, recorder=run.recorder)
    return disclosure_findings(run.expectation, run.system, now, run.recorder)
