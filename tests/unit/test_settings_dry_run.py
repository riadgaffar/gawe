"""M30 S3: the dry run of a draft against recent decisions.

Each recorded decision from the last 7 days is re-evaluated under its run's own version and under
the draft; only the settings differ between the two. The result counts changes by outcome, lists
the changed steps without argument values, lists the runs that keep their version, and is saved
with the proposal. The draft is seen only inside the dry run.
"""

import json
import threading
from pathlib import Path
from typing import Any

from tests.flow import Clock
from tests.helpers import signer

from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.wiring import assemble, memory_stores
from gawe.apps import contract_review as cr
from gawe.llm.fake import FakeProvider

DANA = Identity("t1", "dana", frozenset({"admin"}))
ALICE = Identity("t1", "alice", frozenset({"case_manager"}))
SUMMARY = "Mutual, capped liability."


def rating(level: str, contract: str = "C-1001") -> dict[str, Any]:
    args = {"contract_id": contract, "risk_level": level, "summary": SUMMARY}
    return {"steps": [{"id": "rate", "tool": "crm.write_assessment", "args": args}]}


class Desk:
    """Contract review with its shipped rules over memory stores, a clock and scripted plans."""

    def __init__(self, path: Path) -> None:
        self.clock, self.stores = Clock(), memory_stores()
        self.provider = FakeProvider([])
        self.svc = assemble(
            cr.bundle(path),
            stores=self.stores,
            signer=signer(),
            provider=self.provider,
            background=InlineBackground(),
            clock=self.clock,
        )
        changes = self.svc._settings
        assert changes is not None and changes.dry_run is not None
        self.changes, self.dry = changes, changes.dry_run

    def run(self, level: str, contract: str = "C-1001") -> str:
        self.provider._script.append(rating(level, contract))
        return self.svc.start_run(
            ALICE, objective="Rate the contract", profile="contract_review"
        ).run_id

    def draft(self, **changes: Any) -> dict[str, Any]:
        return {**dict(cr.DEFAULT_SETTINGS), **changes}


def test_a_loosening_shows_the_steps_that_would_go_through(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    waiting = d.run("low")  # every low needs legal today
    result = d.dry("t1", d.draft(review_levels_always=[]))
    assert (result["considered"], result["changed"]) == (1, 1)
    assert result["changes"] == {"needs_approval->allow": 1}
    (step,) = result["steps"]
    assert (step["run_id"], step["step_id"], step["tool"]) == (
        waiting,
        "rate",
        "crm.write_assessment",
    )
    assert "low-risk-needs-legal" in step["before"]["rule_ids"]
    assert step["before"]["approver_role"] == "legal_reviewer"
    assert step["after"] == {
        "outcome": "allow",
        "rule_ids": ["crm-assessment-allowed"],
        "approver_role": None,
    }
    assert result["in_progress"] == [
        {"run_id": waiting, "status": "paused_for_approval", "settings_version": 1}
    ]
    assert "can't show a different plan" in result["note"]


def test_a_tightening_shows_the_steps_that_would_wait(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.run("medium")
    result = d.dry("t1", d.draft(review_levels_always=["low", "medium"]))
    assert result["changes"] == {"allow->needs_approval": 1}
    assert result["in_progress"] == []  # the medium rating went through


def test_a_draft_that_changes_nothing_reports_nothing(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.run("medium")
    d.run("low")
    result = d.dry("t1", d.draft(blocked_domains=["evil.example"]))
    assert (result["considered"], result["changed"], result["steps"]) == (2, 0, [])


def test_a_retired_tool_version_is_skipped_and_counted(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    run_id = d.run("medium")
    steps = d.stores.steps
    key = (run_id, "rate")
    steps._steps[key] = steps._steps[key].model_copy(update={"tool_version": "2.0.0"})  # type: ignore[attr-defined]
    result = d.dry("t1", d.draft(review_levels_always=["low", "medium"]))
    assert (result["considered"], result["skipped"], result["changed"]) == (0, 1, 0)


def test_only_the_last_seven_days_count(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.run("low")
    d.clock.advance(days=8)
    recent = d.run("low")
    result = d.dry("t1", d.draft(review_levels_always=[]))
    assert [s["run_id"] for s in result["steps"]] == [recent]
    assert result["window_days"] == 7


def test_the_cap_bounds_how_many_steps_are_checked(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    for _ in range(3):
        d.run("low")
    d.dry._cap = 2  # type: ignore[attr-defined]
    result = d.dry("t1", d.draft(review_levels_always=[]))
    assert result["considered"] + result["skipped"] == 2 and result["cap"] == 2


def test_no_argument_value_is_in_the_result(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.run("low")
    text = json.dumps(d.dry("t1", d.draft(review_levels_always=[])))
    for value in ("C-1001", SUMMARY, '"low"', "45000"):
        assert value not in text


def test_the_draft_is_seen_only_inside_the_dry_run(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    settings = d.changes.settings
    seen: dict[str, Any] = {}

    def other_thread() -> None:
        seen["other"] = settings.for_tenant("t1")["review_levels_always"]

    with settings.drafting("t1", d.draft(review_levels_always=[])):
        seen["inside"] = settings.for_tenant("t1")["review_levels_always"]
        thread = threading.Thread(target=other_thread)
        thread.start()
        thread.join()
    assert seen == {"inside": [], "other": ["low"]}
    assert settings.for_tenant("t1")["review_levels_always"] == ["low"]


def test_each_proposal_saves_its_dry_run_and_settings_runs_are_left_out(tmp_path: Path) -> None:
    d = Desk(tmp_path)
    d.run("low")
    first, _ = d.svc.propose_settings(DANA, d.draft(review_levels_always=[]))
    stored = d.stores.settings.get("t1", "contract_review", first.version)
    assert stored is not None and stored.dry_run == first.dry_run
    assert first.dry_run["changes"] == {"needs_approval->allow": 1}
    second, _ = d.svc.propose_settings(DANA, d.draft(review_levels_always=["medium", "low"]))
    assert second.dry_run["considered"] == 1  # the first settings run's step isn't counted
