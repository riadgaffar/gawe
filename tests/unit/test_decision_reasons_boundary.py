"""M34 D4: GAWE does not feed an approver's reason into its models or policy. M36 D8: nor the
approver's name.

The Reader and Planner run once per run, at planning, before any step can wait for approval, so no
model call follows a decision in the same run. The reason could travel next to:
- a later policy evaluation in the same run (run A: an approved rating, then an email);
- a later run in the tenant: its Reader and Planner, and its policy's history, which reads run A's
  rating of the same contract (run B).

The fixture is asserted first, so the test can't pass by never reaching those calls. Then the
reason must be in none of the recorded inputs, in no audit payload GAWE writes, and in neither
run's record.

Names (M36) live only in the people directory, which the engine has no handle on. So the name
check is a guard: bob's name is a unique marker, served over HTTP from the same process as the
UI would ask for it, before and after his decision, and it must reach nothing the reason can't.
"""

from pathlib import Path
from typing import Any

import pytest
from tests.unit.test_apps_contract_review import ALICE, BOB, CLEAN_READ, World, get, step

from gawe.api.app import create_app
from gawe.api.auth import TokenAuthenticator, hash_token, new_token
from gawe.api.people import PeopleDirectory, Person
from gawe.core.audit import AuditLog
from gawe.core.history import History

REASON = "REASON-7f3e2a91: rated low only because procurement signed off"
NAME = "NAME-5c1d88e0 Bob"  # M36: bob's display name, a marker
CONTRACT = "C-1001"


def assess(level: str) -> dict[str, Any]:
    args = {"contract_id": CONTRACT, "risk_level": level, "summary": "Reviewed."}
    return step("assess", "crm.write_assessment", args, ("get",))


def test_a_reason_reaches_no_model_policy_input_or_audit_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mail = step(
        "mail",
        "email.send",
        {"to": "legal@acme.example", "subject": "Rated", "body": "Rating recorded."},
        ("assess",),
    )
    plan_a = {"steps": [get(CONTRACT), assess("low"), mail]}  # since M17 a low waits for legal
    plan_b = {"steps": [get(CONTRACT), assess("medium")]}
    w = World(tmp_path, [CLEAN_READ, plan_a, CLEAN_READ, plan_b])

    phase = ["before"]
    policy_inputs: list[tuple[str, str]] = []
    history_reads: list[tuple[str, Any]] = []
    audit_payloads: list[str] = []

    engine = w.service._orch._policy
    original_evaluate = type(engine).evaluate

    def evaluate(self: Any, ctx: Any) -> Any:
        policy_inputs.append((phase[0], repr(ctx)))
        return original_evaluate(self, ctx)

    original_read = History.read

    def read(self: Any, *args: Any, **kw: Any) -> Any:
        result = original_read(self, *args, **kw)
        history_reads.append((phase[0], result))
        return result

    original_record = AuditLog.record

    def record(self: Any, *args: Any, **kw: Any) -> Any:
        audit_payloads.append(repr((args, kw)))
        return original_record(self, *args, **kw)

    monkeypatch.setattr(type(engine), "evaluate", evaluate)
    monkeypatch.setattr(History, "read", read)
    monkeypatch.setattr(AuditLog, "record", record)

    # M36: the names the UI would show, from a directory the API serves in this process.
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    tokens = {"alice": new_token(), "bob": new_token()}
    directory = PeopleDirectory(
        {(BOB.tenant_id, BOB.user_id): Person(BOB.user_id, "person", NAME, "bob@acme.example")}
    )
    auth = TokenAuthenticator(
        {hash_token(tokens["alice"]): ALICE, hash_token(tokens["bob"]): BOB}, directory
    )
    http = TestClient(create_app(service=w.service, authenticator=auth, people=directory))

    def names_seen() -> list[str]:
        alice = {"Authorization": f"Bearer {tokens['alice']}"}
        bob = {"Authorization": f"Bearer {tokens['bob']}"}
        found = http.get("/v1/people", params={"id": [BOB.user_id]}, headers=alice).json()
        return [p["name"] for p in found] + [http.get("/v1/me", headers=bob).json()["name"]]

    # Run A: the low rating waits for legal; bob approves it with the reason.
    run_a = w.run()
    assert w.status(run_a) == "paused_for_approval"
    assert names_seen() == [NAME, NAME]  # the name is there to leak
    (item,) = w.service.inbox(BOB)
    assert item.tool == "crm.write_assessment"
    phase[0] = "after_decision"
    w.service.decide(
        BOB, item.approval_id, decision="approved", action_hash=item.action_hash, comment=REASON
    )
    assert w.status(run_a) == "completed"
    assert w.service.get_run(ALICE, run_a).steps[1].decision.comment == REASON  # it is stored
    assert names_seen() == [NAME, NAME]

    # Run B: same tenant, same contract.
    phase[0] = "run_b"
    calls_before_b = len(w.llm.requests)
    run_b = w.run()
    assert w.status(run_b) in {"completed", "paused_for_approval"}

    # The fixture did its job.
    assert any(p == "after_decision" for p, _ in policy_inputs), "no policy check after deciding"
    assert any(p == "run_b" for p, _ in policy_inputs), "run B evaluated no policy"
    assert len(w.llm.requests) - calls_before_b == 2, "run B made no Reader and Planner calls"
    b_reads = [r for p, r in history_reads if p == "run_b"]
    assert any(e.run_id == run_a for r in b_reads for e in r.entries), "B never read A's rating"

    # And the reason went nowhere.
    seen = [text for _, text in policy_inputs]
    seen += [repr(r) for _, r in history_reads]
    seen += [repr(request) for request in w.llm.requests]
    seen += audit_payloads
    stores = w.service._runs
    seen += [repr(stores.get(run_a)), repr(stores.get(run_b))]
    leaked = [text[:120] for text in seen if "REASON-7f3e2a91" in text or "NAME-5c1d88e0" in text]
    assert leaked == []
