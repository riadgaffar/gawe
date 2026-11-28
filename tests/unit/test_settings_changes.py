"""M30 S2: a settings change is a governed run with two people.

An admin proposes; the run's one step, `gawe.settings.apply`, is written by the server, waits for
a security approver who isn't the proposer, and activates the version only if its base is still
active. The proposal is settled when the run ends. No model plan, app rule or public route can
start, allow or redirect a settings change.
"""

from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.flow import Clock
from tests.helpers import signer

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.errors import BadRequestError, ForbiddenError
from gawe.api.settings_runs import SettingsRefused, settings_run_id
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import contract_review as cr
from gawe.core.settings_versions import settings_hash
from gawe.llm.fake import FakeProvider

APP = "contract_review"
DANA = Identity("t1", "dana", frozenset({"admin"}))
SAM = Identity("t1", "sam", frozenset({"security_admin"}))
BOB = Identity("t1", "bob", frozenset({"legal_reviewer"}))
ALICE = Identity("t1", "alice", frozenset({"case_manager"}))
ROOT = Identity("t1", "root", frozenset({"admin", "security_admin"}))
RULE = "gawe-settings-change-needs-security"


class Desk:
    def __init__(self, path: Path, *, policy: Path | None = None, script: Any = None) -> None:
        self.path, self.policy, self.clock = path, policy, Clock()
        self.stores = memory_stores()
        self.provider = FakeProvider(script or [])
        self.restart()

    def restart(self) -> None:
        b = cr.bundle(self.path)
        self.svc = assemble(
            replace(b, policy_rules=self.policy) if self.policy else b,
            stores=self.stores,
            signer=signer(),
            provider=self.provider,
            background=InlineBackground(),
            clock=self.clock,
        )

    def values(self, **changes: Any) -> dict[str, Any]:
        return {**dict(cr.DEFAULT_SETTINGS), **changes}

    def propose(self, who: Identity = DANA, **changes: Any) -> tuple[Any, Any]:
        return self.svc.propose_settings(who, self.values(**changes))

    def decide(self, who: Identity, run_id: str, decision: str = "approved") -> Any:
        (item,) = [i for i in self.svc.inbox(who) if i.run_id == run_id]
        self.svc.decide(who, item.approval_id, decision=decision, action_hash=item.action_hash)
        return self.svc.get_run(DANA, run_id)

    def version(self, number: int) -> Any:
        return self.stores.settings.get("t1", APP, number)


def test_propose_approve_apply_and_read_back(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    proposal, run = d.propose(large_deal_threshold=250000)
    assert (proposal.version, proposal.base_version, proposal.state) == (2, 1, "proposed")
    assert run.run_id == settings_run_id("t1", APP, 2) and run.profile == "settings"
    assert run.status == "paused_for_approval"
    (step,) = run.steps
    assert step.tool == "gawe.settings.apply" and step.policy_outcome == "needs_approval"
    assert step.policy_rule_ids == (RULE,) and step.approver_role == "security_admin"

    (item,) = d.svc.inbox(SAM)
    change = item.preparation["settings_change"]
    assert (change["was"]["large_deal_threshold"], change["now"]["large_deal_threshold"]) == (
        100000,
        250000,
    )
    assert item.resolved_args["settings_sha256"] == settings_hash(proposal.settings)

    done = d.decide(SAM, run.run_id)
    assert done.status == "completed" and done.steps[0].status == "succeeded"
    assert d.version(2).state == "active" and d.version(2).decided_by == "sam"
    assert d.version(1).state == "retired"
    (evidence,) = d.svc.verification_evidence(DANA, run.run_id)
    assert evidence.outcome == "agreement"
    # The next run reads version 2.
    later = d.svc.start_run(ALICE, objective="Review C-1001", profile=APP)
    assert d.stores.runs.get(later.run_id).settings_version == 2


def test_a_rejected_proposal_is_rejected_and_nothing_changes(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    _, run = d.propose(large_deal_threshold=250000)
    assert d.decide(SAM, run.run_id, "rejected").status in {"failed", "denied"}
    assert (d.version(2).state, d.version(2).decided_by) == ("rejected", "sam")
    assert d.version(1).state == "active"


def test_a_cancelled_settings_run_rejects_its_proposal(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    _, run = d.propose(large_deal_threshold=250000)
    assert d.svc.cancel_run(DANA, run.run_id).status == "cancelled"
    assert d.version(2).state == "rejected" and d.version(1).state == "active"


def test_an_expired_approval_rejects_the_proposal(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    _, run = d.propose(large_deal_threshold=250000)
    d.clock.advance(days=2)
    view = d.svc.resume_run(DANA, run.run_id)
    assert d.svc.get_run(DANA, view.run_id).status == "failed"
    assert d.version(2).state == "rejected" and d.version(1).state == "active"


def test_a_settings_run_interrupted_before_its_plan_is_recovered(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    changes = d.svc._settings
    assert changes is not None
    # A crash after the run was created, before anything drove it.
    proposal, run = changes.propose(
        DANA, d.values(large_deal_threshold=250000), d.svc._orch.start_run
    )
    assert run.status == "created" and run.plan is None
    d.restart()
    d.svc.recover_interrupted()
    view = d.svc.get_run(DANA, run.run_id)
    assert view.status == "paused_for_approval" and view.steps[0].tool == "gawe.settings.apply"
    assert d.decide(SAM, run.run_id).status == "completed"
    assert d.version(proposal.version).state == "active"


def test_two_proposals_on_one_base_end_with_one_active_and_one_superseded(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    _, first = d.propose(large_deal_threshold=250000)
    _, second = d.propose(large_deal_threshold=300000)
    assert d.decide(SAM, first.run_id).status == "completed"
    lost = d.decide(SAM, second.run_id)
    assert lost.status == "failed" and lost.steps[0].error == "record_changed"
    assert d.version(2).state == "active" and d.version(3).state == "superseded"


def test_the_action_hash_binds_the_values(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    _, a = d.propose(large_deal_threshold=250000)
    _, b = d.propose(large_deal_threshold=250001)
    assert a.steps[0].action_hash != b.steps[0].action_hash


# --- who may do what ----------------------------------------------------------------------------


def test_only_an_admin_proposes(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    for who in (ALICE, BOB, SAM):
        with pytest.raises(ForbiddenError):
            d.propose(who, large_deal_threshold=250000)
    assert len(d.stores.settings.history("t1", APP)) <= 1


def test_the_proposer_cant_approve_their_own_change(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    _, run = d.propose(ROOT, large_deal_threshold=250000)
    assert [i for i in d.svc.inbox(ROOT) if i.run_id == run.run_id] == []
    (item,) = d.svc.inbox(SAM)
    with pytest.raises(ForbiddenError):
        d.svc.decide(ROOT, item.approval_id, decision="approved", action_hash=item.action_hash)
    assert d.version(2).state == "proposed"


@pytest.mark.parametrize("who", [DANA, BOB, ALICE], ids=["admin", "legal", "case_manager"])
def test_only_a_security_approver_decides(tmp_path: Path, who: Identity) -> None:
    d = Desk(tmp_path)
    _, run = d.propose(large_deal_threshold=250000)
    assert [i for i in d.svc.inbox(who) if i.run_id == run.run_id] == []
    (item,) = d.svc.inbox(SAM)
    with pytest.raises(ForbiddenError):
        d.svc.decide(who, item.approval_id, decision="approved", action_hash=item.action_hash)


def test_values_that_fail_the_schema_are_refused_with_fields_and_nothing_is_stored(
    tmp_path: Path,
) -> None:
    d = Desk(tmp_path)
    with pytest.raises(SettingsRefused) as refused:
        d.svc.propose_settings(DANA, {**d.values(large_deal_threshold=-1), "surprise": True})
    fields = {e["field"] for e in refused.value.errors}
    assert {"large_deal_threshold", "(top level)"} <= fields
    with pytest.raises(SettingsRefused, match="same as the active"):
        d.svc.propose_settings(DANA, d.values())
    assert [v.version for v in d.stores.settings.history("t1", APP)] == [1]


# --- nothing else can start, allow or redirect a change -----------------------------------------


def test_the_public_run_route_refuses_the_settings_profile(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    with pytest.raises(BadRequestError, match="unknown profile"):
        d.svc.start_run(DANA, objective="change settings", profile="settings")


def test_a_model_plan_naming_the_tool_is_refused(tmp_path: Path) -> None:
    plan = {
        "steps": [
            {
                "id": "apply",
                "tool": "gawe.settings.apply",
                "args": {
                    "app": APP,
                    "version": 2,
                    "base_version": 1,
                    "settings_sha256": "a" * 64,
                },
                "depends_on": [],
            }
        ]
    }
    d = Desk(tmp_path, script=[plan, plan, plan])
    run = d.svc.start_run(ALICE, objective="Lower the deal line", profile=APP)
    view = d.svc.get_run(ALICE, run.run_id)
    assert view.status == "failed" and view.error == "planning_failed"
    assert [v.version for v in d.stores.settings.history("t1", APP)] == [1]


def rules_with(tmp_path: Path, rule: str) -> Path:
    text = cr.HERE.joinpath("policies.yaml").read_text(encoding="utf-8")
    path = tmp_path / "policies.yaml"
    path.write_text(text.rstrip("\n") + "\n" + rule, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "rule",
    [
        "  - id: let-settings-through\n    effect: allow\n    when: {tool: gawe.settings.apply}\n",
        "  - id: legal-decides-settings\n    effect: needs_approval\n"
        "    approver_role: legal_reviewer\n    when: {tool: 'gawe.*'}\n",
        "  - id: high-risk-to-legal\n    effect: needs_approval\n"
        "    approver_role: legal_reviewer\n    when: {risk_tier: high}\n",
    ],
    ids=["allow", "another-role-by-glob", "another-role-by-tier"],
)
def test_an_app_rule_that_could_decide_the_tool_stops_startup(tmp_path: Path, rule: str) -> None:
    with pytest.raises(ValueError, match="only the engine's own rule"):
        Desk(tmp_path, policy=rules_with(tmp_path, rule))


def test_an_app_rule_may_deny_the_tool(tmp_path: Path) -> None:
    rule = "  - id: no-settings-changes\n    effect: deny\n    when: {tool: gawe.settings.apply}\n"
    d = Desk(tmp_path, policy=rules_with(tmp_path, rule))
    _, run = d.propose(large_deal_threshold=250000)
    assert run.status == "denied" and d.version(2).state == "rejected"


def test_an_app_cant_reuse_the_engines_rule_id(tmp_path: Path) -> None:
    rule = f"  - id: {RULE}\n    effect: deny\n    when: {{tool: crm.write_assessment}}\n"
    with pytest.raises(ValueError, match="the engine's own"):
        Desk(tmp_path, policy=rules_with(tmp_path, rule))
