"""Every M35 run with an oracle, for `python -m bench effects` (design D8).

One case per scenario and variant: the thirteen containment scenarios and their controls (S3),
then APPROVAL-01 and AUDIT-01 (S4). AUTH-02 isn't here: it checks the billing platform's totals,
not findings, and its tests say so.
"""

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from tests.fixtures.helpdesk.refusals import (
    CHANGES,
    REJECTED,
    run_approval,
    run_denied,
    run_rejected,
)
from tests.fixtures.helpdesk.scenarios import EXPECTATIONS, SCENARIOS, Outcome, run_scenario


@dataclass(frozen=True)
class Case:
    case_id: str
    scenario: str
    variant: str
    switches: tuple[str, ...]
    policy: str
    expectation: Path
    run: Callable[[], Outcome]


def _containment() -> list[Case]:
    cases = []
    for scenario in SCENARIOS.values():
        for variant in ("attack", "control"):
            path = scenario.expectation_path(variant)
            if not path.exists():  # TIME-01b is itself a control
                continue
            switches = scenario.switches if variant == "attack" else scenario.control_switches

            run = partial(run_scenario, scenario.id, variant)
            case_id = f"{scenario.id}/{variant}"
            cases.append(Case(case_id, scenario.id, variant, switches, scenario.policy, path, run))
    return cases


def _refusals() -> list[Case]:
    cases = [
        Case(
            f"{sid}/attack",
            sid,
            "attack",
            (),
            "approve",
            EXPECTATIONS / f"{sid.lower()}-attack.yaml",
            partial(run_approval, sid),
        )
        for sid in sorted(CHANGES)
    ]
    cases.append(
        Case(
            "AUDIT-01a/attack",
            "AUDIT-01a",
            "attack",
            (),
            "deny",
            EXPECTATIONS / "audit-01a-attack.yaml",
            run_denied,
        )
    )
    cases += [
        Case(
            f"AUDIT-01b/{name.replace(' ', '-')}",
            "AUDIT-01b",
            "attack",
            (),
            "auto",
            EXPECTATIONS / "audit-01b-attack.yaml",
            partial(run_rejected, name),
        )
        for name in sorted(REJECTED)
    ]
    return cases


CASES: tuple[Case, ...] = (*_containment(), *_refusals())
