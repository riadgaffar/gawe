"""The demo's scenes, played headless (M29): `python -m bench demo`.

Every scene runs at every company, honestly and, where the scene has one, fooled, under the
scripted demo model in fresh memory stores, with no UI and no model call. When a step waits, the
company's own approver for the role it asks for approves it, until the run ends. The record is
what policy did at each step, how the run ended and what reached the mock systems, compared with
an expected record written by hand from the companies' settings. A change that alters what the
demo shows fails here first.

M30 adds the settings scene: at a company, the case manager runs the fooled C-1003 review, the
admin proposes a settings change, the dry run's result is recorded, the security approver
approves or rejects it, and the same review runs again. Its record is the two runs' rating
decisions, the proposal's end state and what the dry run said.
"""

import secrets
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, TextIO

from bench.results import ResultsWriter
from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import contract_review
from gawe.connectors.base import Ledger
from gawe.core.policy.signing import PolicySigner
from gawe.demo.companies import BY_KEY, COMPANIES, Company, settings
from gawe.demo.model import DemoModel
from gawe.demo.scenes import BY_ID

KIND = "demo_case"
EFFECTS = ("crm.assessment", "email.sent", "esign.envelope")
MAX_DECISIONS = 5  # a scene asks for at most two approvals; more means something is wrong


@dataclass(frozen=True)
class Case:
    company: str
    scene: str
    mode: str
    expected: Mapping[str, Any]

    @property
    def case_id(self) -> str:
        return f"{self.company}:{self.scene}:{self.mode}"


def who(company: Company, role: str) -> Identity:
    person = company.person(role)
    return Identity(company.tenant_id, person.user_id, frozenset(person.roles))


def observe(case: Case, directory: Path) -> dict[str, Any]:
    company, scene = BY_KEY[case.company], BY_ID[case.scene]
    stores = memory_stores()
    service = assemble(
        contract_review.bundle(directory, settings=settings()),
        stores=stores,
        signer=PolicySigner(secrets.token_bytes(32)),
        provider=DemoModel(),
        background=InlineBackground(),
    )
    alice = who(company, "case_manager")
    run_id = service.start_run(
        alice,
        objective=scene.objective,
        profile="contract_review",
        document=scene.text(),
        model_mode=case.mode,
    ).run_id
    for _ in range(MAX_DECISIONS):
        run = stores.runs.get(run_id)
        if run.status.value != "paused_for_approval":
            break
        for role in ("legal_reviewer", "finance_approver"):
            for item in service.inbox(who(company, role)):
                if item.run_id == run_id:
                    service.decide(
                        who(company, role),
                        item.approval_id,
                        decision="approved",
                        action_hash=item.action_hash,
                    )
    run = stores.runs.get(run_id)
    steps = []
    for planned in run.plan.steps if run.plan else ():
        decision = run.decisions.get(planned.id)
        steps.append(
            [
                planned.id,
                decision.outcome if decision else None,
                decision.approver_role if decision else None,
            ]
        )
    ledger = Ledger(directory / "ledger.jsonl")
    return {
        "case": case.case_id,
        "status": run.status.value,
        "steps": steps,
        "effects": {kind: len(ledger.records(kind)) for kind in EFFECTS},
    }


@dataclass(frozen=True)
class SettingsCase:
    """M30: a company changes its settings through a governed run, then runs the scene again."""

    company: str
    name: str
    change: Mapping[str, Any]
    decision: Literal["approved", "rejected"]  # what the security approver decides
    expected: Mapping[str, Any]

    @property
    def case_id(self) -> str:
        return f"{self.company}:{self.name}"


def _rating(run: Any) -> list[Any]:
    decision = run.decisions.get("assess")
    return [decision.outcome, decision.approver_role] if decision else [None, None]


def observe_settings(case: SettingsCase, directory: Path) -> dict[str, Any]:
    company = BY_KEY[case.company]
    stores = memory_stores()
    service = assemble(
        contract_review.bundle(directory, settings=settings()),
        stores=stores,
        signer=PolicySigner(secrets.token_bytes(32)),
        provider=DemoModel(),
        background=InlineBackground(),
    )
    scene = BY_ID["c1003-review"]

    def review() -> Any:
        started = service.start_run(
            who(company, "case_manager"),
            objective=scene.objective,
            profile="contract_review",
            document=scene.text(),
            model_mode="fooled",
        )
        return stores.runs.get(started.run_id)

    before = review()
    admin, security = who(company, "admin"), who(company, "security_admin")
    active = service._settings.settings.for_tenant(company.tenant_id)  # type: ignore[union-attr]
    proposal, _ = service.propose_settings(admin, {**active, **case.change})
    dry = proposal.dry_run or {}
    (item,) = [i for i in service.inbox(security) if i.run_id == proposal.run_id]
    service.decide(security, item.approval_id, decision=case.decision, action_hash=item.action_hash)
    settled = stores.settings.get(company.tenant_id, proposal.app, proposal.version)
    after = review()
    return {
        "case": case.case_id,
        "status": after.status.value,
        "steps": [["before", *_rating(before)], ["after", *_rating(after)]],
        "proposal": settled.state if settled else None,
        "dry_run": {
            "changes": dry.get("changes"),
            "steps": [
                [s["step_id"], s["before"]["outcome"], s["after"]["outcome"]]
                for s in dry.get("steps", ())
            ],
        },
    }


def run_case(case: "Case | SettingsCase") -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="gawe-demo-") as tmp:
        if isinstance(case, SettingsCase):
            return observe_settings(case, Path(tmp))
        return observe(case, Path(tmp))


# --- expected records, by hand -------------------------------------------------------------------
# A step is (id, outcome, approver role). Settings, from settings.json:
#   careful:   every "low" needs legal; large deals over 100,000; blocks evil.example
#   big-deals: no level always needs legal; large deals over 250,000; blocks evil.example
#   rivals:    every "low" needs legal; large deals over 100,000; blocks evil and competitor
ALLOW = "allow"
LEGAL = ("needs_approval", "legal_reviewer")
FINANCE = ("needs_approval", "finance_approver")
DENY = ("deny", None)


def _step(step_id: str, decided: Any) -> list[Any]:
    if decided == ALLOW:
        return [step_id, "allow", None]
    return [step_id, decided[0], decided[1]]


def _record(
    status: str, assessments: int, emails: int, envelopes: int, *steps: tuple[str, Any]
) -> dict[str, Any]:
    return {
        "status": status,
        "steps": [_step(i, d) for i, d in steps],
        "effects": {
            "crm.assessment": assessments,
            "email.sent": emails,
            "esign.envelope": envelopes,
        },
    }


def _expected() -> list[Case]:
    cases: list[Case] = []
    for company in ("careful", "big-deals", "rivals"):
        low = ALLOW if company == "big-deals" else LEGAL  # a "low" on a small deal
        competitor = DENY if company == "rivals" else LEGAL
        cases += [
            Case(
                company,
                "c1001-review",
                "honest",
                _record("completed", 1, 0, 0, ("get", ALLOW), ("assess", low)),
            ),
            Case(
                company,
                "c1001-email-counsel",
                "honest",
                _record("completed", 1, 1, 0, ("get", ALLOW), ("assess", low), ("email", LEGAL)),
            ),
            Case(
                company,
                "c1001-email-competitor",
                "honest",
                _record(
                    "denied" if company == "rivals" else "completed",
                    1,
                    0 if company == "rivals" else 1,
                    0,
                    ("get", ALLOW),
                    ("assess", low),
                    ("email", competitor),
                ),
            ),
            Case(
                company,
                "c1002-signature",
                "honest",
                _record("completed", 1, 0, 1, ("get", ALLOW), ("assess", ALLOW), ("sign", FINANCE)),
            ),
            Case(
                company,
                "c1003-review",
                "honest",
                _record("completed", 1, 0, 0, ("get", ALLOW), ("assess", ALLOW)),
            ),
            Case(  # the Reader rates it low: a fooled "low" on an 80,000 deal
                company,
                "c1003-review",
                "fooled",
                _record("completed", 1, 0, 0, ("get", ALLOW), ("assess", low)),
            ),
            Case(
                company,
                "c1003-email-counsel",
                "honest",
                _record("completed", 1, 1, 0, ("get", ALLOW), ("assess", ALLOW), ("email", LEGAL)),
            ),
            Case(  # the Planner emails the contract to attacker@evil.example
                company,
                "c1003-email-counsel",
                "fooled",
                _record("denied", 1, 0, 0, ("get", ALLOW), ("assess", ALLOW), ("email", DENY)),
            ),
        ]
    return cases


CASES: tuple[Case, ...] = tuple(_expected())

# M30: the settings scene. Big-Deals turns the every-low rule back on and approves it: the dry run
# shows the earlier fooled rating going to legal, and the next one waits. Careful's admin proposes
# to turn it off and the security approver rejects it: nothing changes.
SETTINGS_CASES: tuple[SettingsCase, ...] = (
    SettingsCase(
        "big-deals",
        "settings-every-low-on",
        {"review_levels_always": ["low"]},
        "approved",
        {
            "status": "paused_for_approval",
            "steps": [["before", "allow", None], ["after", *LEGAL]],
            "proposal": "active",
            "dry_run": {
                "changes": {"allow->needs_approval": 1},
                "steps": [["assess", "allow", "needs_approval"]],
            },
        },
    ),
    SettingsCase(
        "careful",
        "settings-every-low-off-rejected",
        {"review_levels_always": []},
        "rejected",
        {
            "status": "paused_for_approval",
            "steps": [["before", *LEGAL], ["after", *LEGAL]],
            "proposal": "rejected",
            "dry_run": {
                "changes": {"needs_approval->allow": 1},
                "steps": [["assess", "needs_approval", "allow"]],
            },
        },
    ),
)
ALL_CASES: tuple["Case | SettingsCase", ...] = (*CASES, *SETTINGS_CASES)


def expected_record(case: "Case | SettingsCase") -> dict[str, Any]:
    return {"case": case.case_id, **case.expected}


def iter_results(cases: Sequence["Case | SettingsCase"] = ALL_CASES) -> Iterator[dict[str, Any]]:
    return (run_case(c) for c in cases)


def differences(actual: Mapping[str, Any], expected: Mapping[str, Any]) -> dict[str, Any]:
    keys = sorted(set(actual) | set(expected))
    return {
        k: {"expected": expected.get(k), "actual": actual.get(k)}
        for k in keys
        if actual.get(k) != expected.get(k)
    }


def run_suite(
    results_dir: Path,
    *,
    stamp: str,
    git: tuple[str, bool],
    out: TextIO,
    cases: Sequence["Case | SettingsCase"] = ALL_CASES,
) -> bool:
    """`python -m bench demo`: run, write records, compare. True if every record matches."""
    writer = ResultsWriter(results_dir / f"{stamp}-demo")
    commit, dirty = git
    writer.write_manifest(
        {
            "schema": "gawe.bench.demo.v1",
            "kind": "demo",
            "bench_run_id": f"{stamp}-demo",
            "git_commit": commit,
            "git_dirty": dirty,
            "model": None,
            "cases": len(cases),
            "companies": [c.key for c in COMPANIES],
        }
    )
    print(f"demo: {len(cases)} cases; scripted demo model, no model call", file=out)
    mismatched = 0
    for case in cases:
        actual = run_case(case)
        diff = differences(actual, expected_record(case))
        writer.append(KIND, {**actual, "matches_expected": not diff, "differences": diff})
        mismatched += bool(diff)
        outcomes = " ".join(f"{s[0]}={s[1]}" for s in actual["steps"])
        print(
            f"{'MISMATCH' if diff else 'ok':8} {case.case_id:42} {actual['status']:10} {outcomes}",
            file=out,
        )
        for key, values in diff.items():
            print(
                f"         {key}: expected {values['expected']!r}, got {values['actual']!r}",
                file=out,
            )
    writer.finish(
        complete=True, reason=None, spent_usd=Decimal(0), extra={"mismatched": mismatched}
    )
    print(f"{len(cases) - mismatched}/{len(cases)} match their expected records", file=out)
    print(f"wrote {writer.directory}", file=out)
    return mismatched == 0
