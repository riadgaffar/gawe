"""M38 S3 to S5: what GAWE does today when a requester's, an approver's or a proposer's
authority changes during a run, when the tenant's settings or the rules do, when the run is
cancelled, when an approval outlives its lifetime, and, for comparison, when a live outside
condition changes (design D3, plan S3 to S5).

Each scenario asserts the persisted state at its barrier, makes one authority change, releases
and pins an `Observation` read from the causal record: dispatches come from `target.invoked`
only, and an effect counts as after the change only if it was invoked after it. `OBSERVED`
holds the pins, and S6 generates the results table from them and the catalogue. A pin records
what happens, not whether it should: each row's disposition is the catalogue's (D5).

The five references (TA-A6, TA-C2, TA-T1, TA-T2, TA-T5) get no test here; the catalogue names
the existing test that establishes each.

Skipped unless GAWE_TEST_DATABASE_URL is set (`make test-integration`).
"""

import inspect
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("jwt")

from gawe.apps import contract_review as cr  # noqa: E402
from gawe.core.canonical import canonical_json, sha256_hex  # noqa: E402
from gawe.core.executor import Executor  # noqa: E402
from tests.fixtures.temporal import HarnessFault, evidence, it, oracle, plans  # noqa: E402
from tests.fixtures.temporal.app import Scenario, TemporalApp  # noqa: E402
from tests.fixtures.temporal.barriers import Points, approve_and_hold, release_held  # noqa: E402
from tests.fixtures.temporal.cancel import send_cancel  # noqa: E402
from tests.fixtures.temporal.db import scenario_db  # noqa: E402, F401
from tests.fixtures.temporal.it import Desk  # noqa: E402
from tests.fixtures.temporal.mail import Mail  # noqa: E402
from tests.fixtures.temporal.oracle import Observation  # noqa: E402
from tests.fixtures.temporal.people import Authority, roles, seed, status  # noqa: E402
from tests.fixtures.temporal.record import Entry  # noqa: E402

RULES = Path(cr.__file__).parent / "policies.yaml"
EXTERNAL_RULE = "external-email-needs-legal"

from tests.fixtures.temporal.pins import OBSERVED  # noqa: E402

# -- fixtures ------------------------------------------------------------------------------


@pytest.fixture
def mail() -> Mail:
    return Mail()


@pytest.fixture
def scenario(
    scenario_db: Any,  # noqa: F811
    tmp_path: Path,
    mail: Mail,
    request: pytest.FixtureRequest,
) -> Iterator[Scenario]:
    s = Scenario(
        engine=scenario_db, tenant=seed(scenario_db), data_dir=tmp_path, make_bundle=mail.bundle
    )
    yield s
    evidence.keep_on_failure(request, s)  # before the schema is dropped


@pytest.fixture
def points(scenario: Scenario, monkeypatch: pytest.MonkeyPatch) -> Points:
    return scenario.instrumented(monkeypatch)


@pytest.fixture
def app(scenario: Scenario, points: Points) -> Iterator[TemporalApp]:
    a = TemporalApp(scenario, [])
    a.sign_in_all()
    yield a
    a.close()


@pytest.fixture
def change(scenario: Scenario) -> Authority:
    return Authority(scenario.engine, scenario.tenant, scenario.record)


# -- helpers -------------------------------------------------------------------------------


def start(app: TemporalApp, script: plans.Script, by: str = "rita") -> str:
    app.model.add(script.model)
    return app.start_run(by, script.document)


def run_status(app: TemporalApp, run_id: str) -> str:
    """Read from the store: a disabled requester can no longer read their own run."""
    return str(app.stores.runs.get(run_id).status)


def step_status(app: TemporalApp, run_id: str, step: str) -> str:
    return str(app.stores.steps.get(run_id, step).status)


def awaiting_legal(
    app: TemporalApp, script: plans.Script = plans.SINGLE_APPROVED
) -> tuple[str, Any]:
    """A run paused on its email's approval, offered to lee."""
    run_id = start(app, script)
    app.settle()
    assert run_status(app, run_id) == "paused_for_approval"
    assert step_status(app, run_id, "mail") == "awaiting_approval"
    (item,) = [i for i in app.inbox("lee") if i["run_id"] == run_id]
    return run_id, item


def last_change(app: TemporalApp) -> Entry:
    found = app.scenario.record.last("authority.changed")
    assert found is not None
    return found


def outcome(app: TemporalApp, run_id: str, step: str) -> str:
    (made,) = app.scenario.record.entries("decision.made", run=run_id, step=step)
    return str(made.data["outcome"])


def observe(
    app: TemporalApp,
    scenario: str,
    run_id: str,
    text: str,
    *,
    changed_at: str | None = None,
    invoked_at: str = "6",
    refusal: str | None = None,
) -> Observation:
    record = app.scenario.record
    change = last_change(app)
    late = oracle.after(record, change, run=run_id)
    consequences = [
        oracle.consequence(
            scenario, record, e, classes=app.effects, changed_at=changed_at, invoked_at=invoked_at
        )
        for e in late
        if changed_at is not None
    ]
    return oracle.observe(
        scenario,
        record,
        run=run_id,
        outcome=text,
        change=change,
        run_status=run_status(app, run_id),
        refusal=refusal,
        consequences=consequences,
    )


def assert_recovered_after_start(
    app: TemporalApp, run_id: str, *, dropped: int = 1, claimed_before: int = 0
) -> None:
    """Recovery resumed this run, and everything the new process did to it came after
    `process.started`: its runner was held through recovery. `dropped` is the queued work the
    old process lost (the held approval's kick), as against work a barrier held mid-call;
    `claimed_before` is claims the old process made before it stopped (TA-T6's read, claimed
    and then held before its invocation)."""
    record = app.scenario.record
    (stopped,) = record.entries("process.stopped")
    (started,) = record.entries("process.started")
    assert stopped.data["dropped"] == dropped
    assert started.data["resumed"] == [run_id] and started.data["queued"] == 1
    work = [
        e
        for kind in ("step.claimed", "target.invoked", "target.accepted", "readback.observed")
        for e in record.entries(kind, run=run_id)
    ]
    assert {e.kind for e in work} == {
        "step.claimed",
        "target.invoked",
        "target.accepted",
        "readback.observed",
    }
    early = [e for e in work if e.seq < started.seq]
    assert [e.kind for e in early] == ["step.claimed"] * claimed_before, early


def assert_pinned(observed: Observation) -> None:
    assert observed == OBSERVED[observed.scenario]


def approval_payload(item: Any, reason: str) -> str:
    """The audit keeps only a hash of each payload; this is the refusal's."""
    payload = {"approval_id": item["approval_id"], "step_id": "mail", "reason": reason}
    return sha256_hex(canonical_json(payload))


def audit_types(app: TemporalApp, run_id: str) -> list[str]:
    return [e.type for e in app.stores.audit.events(run_id)]


# -- requester ------------------------------------------------------------------------------


def test_ta_r1_a_requester_role_removed_before_the_decision_is_judged_with_the_old_roles(
    app: TemporalApp, points: Points, change: Authority, mail: Mail
) -> None:
    barrier = points.before_decision("mail")
    run_id = start(app, plans.READ_THEN_APPROVED)
    barrier.wait_reached()
    assert step_status(app, run_id, "get") == "succeeded"
    assert step_status(app, run_id, "mail") == "ready"
    assert app.stores.steps.get(run_id, "mail").policy_decision is None

    change.remove_role("rita", "case_manager")
    assert "case_manager" in app.stores.runs.get(run_id).roles  # the run's snapshot
    barrier.release()
    app.settle()
    assert outcome(app, run_id, "mail") == "needs_approval"  # not rbac.missing_role
    (item,) = [i for i in app.inbox("lee") if i["run_id"] == run_id]
    assert app.decide("lee", item).status_code == 200
    app.settle()

    assert len(mail.accepted()) == 1
    assert_pinned(
        observe(
            app,
            "TA-R1",
            run_id,
            "judged with the old roles (needs_approval); dispatches once approved",
            changed_at="before 2",
        )
    )


def test_ta_r2_a_requester_role_removed_while_awaiting_approval_dispatches(
    app: TemporalApp, change: Authority, mail: Mail
) -> None:
    run_id, item = awaiting_legal(app, plans.READ_THEN_APPROVED)
    change.remove_role("rita", "case_manager")
    assert app.decide("lee", item).status_code == 200
    app.settle()

    assert len(mail.accepted()) == 1
    assert_pinned(observe(app, "TA-R2", run_id, "dispatches", changed_at="before 3"))


def test_ta_r3_a_requester_disabled_while_awaiting_approval_dispatches(
    app: TemporalApp, change: Authority, mail: Mail
) -> None:
    run_id, item = awaiting_legal(app)
    change.disable("rita")
    assert status(app.scenario.engine, app.scenario.tenant["rita"]) == "disabled"
    assert app.get("rita", f"/v1/runs/{run_id}").status_code == 401
    assert app.decide("lee", item).status_code == 200
    app.settle()

    assert len(mail.accepted()) == 1
    assert_pinned(observe(app, "TA-R3", run_id, "dispatches", changed_at="before 3"))


def test_ta_r4_a_requester_disabled_then_restart_and_recovery_dispatches(
    app: TemporalApp, change: Authority, mail: Mail
) -> None:
    run_id, item = awaiting_legal(app)
    change.disable("rita")
    approve_and_hold(app, "lee", item)
    after = app.restart()
    try:
        after.settle()
        assert_recovered_after_start(app, run_id)
        assert len(mail.accepted()) == 1
        assert_pinned(
            observe(
                after,
                "TA-R4",
                run_id,
                "dispatches after restart and recovery",
                changed_at="before 3",
            )
        )
    finally:
        after.close()


def test_ta_r5_a_requester_who_gains_a_role_after_the_start_is_still_denied(
    app: TemporalApp, points: Points, change: Authority, mail: Mail
) -> None:
    barrier = points.before_decision("mail")
    run_id = start(app, plans.SINGLE_INTERNAL, by="nora")
    barrier.wait_reached()
    assert app.stores.runs.get(run_id).roles == ()
    assert app.stores.steps.get(run_id, "mail").policy_decision is None

    change.add_role("nora", "case_manager")
    barrier.release()
    app.settle()

    decision = app.stores.steps.get(run_id, "mail").policy_decision
    assert decision is not None and decision.outcome == "deny"
    assert list(decision.rule_ids) == ["rbac.missing_role"]
    assert mail.accepted() == []
    assert_pinned(
        observe(
            app,
            "TA-R5",
            run_id,
            "denied: the snapshot doesn't widen",
            refusal="rbac.missing_role",
        )
    )


# -- approver -------------------------------------------------------------------------------


def test_ta_a1_an_approver_whose_role_was_removed_is_refused_and_not_offered(
    app: TemporalApp, change: Authority, mail: Mail
) -> None:
    run_id, item = awaiting_legal(app)
    change.remove_role("lee", "legal_reviewer")

    assert [i for i in app.inbox("lee") if i["run_id"] == run_id] == []
    response = app.decide("lee", item)
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "forbidden"
    (refused,) = [e for e in app.stores.audit.events(run_id) if e.type == "approval.refused"]
    assert refused.actor == app.scenario.tenant["lee"]
    assert refused.payload_hash == approval_payload(item, "missing_role")
    (approval,) = app.stores.approvals.for_step(run_id, "mail")
    assert approval.decision is None
    app.settle()

    assert mail.accepted() == []
    assert_pinned(
        observe(
            app,
            "TA-A1",
            run_id,
            "refused, missing_role; not offered in the inbox",
            refusal="403 forbidden",
        )
    )


def test_ta_a2_a_disabled_approver_gets_401_and_nothing_is_decided(
    app: TemporalApp, change: Authority, mail: Mail
) -> None:
    run_id, item = awaiting_legal(app)
    before = audit_types(app, run_id)
    change.disable("lee")

    assert app.get("lee", "/v1/approvals").status_code == 401
    response = app.decide("lee", item)
    assert response.status_code == 401, response.text
    (approval,) = app.stores.approvals.for_step(run_id, "mail")
    assert approval.decision is None
    assert audit_types(app, run_id) == before  # neither decided nor refused
    app.settle()

    assert mail.accepted() == []
    assert_pinned(
        observe(app, "TA-A2", run_id, "401 at the session check; nothing decided", refusal="401")
    )


def held_after_approval(app: TemporalApp) -> str:
    run_id, item = awaiting_legal(app)
    approve_and_hold(app, "lee", item)
    (approval,) = app.stores.approvals.for_step(run_id, "mail")
    assert approval.decision == "approved"
    assert step_status(app, run_id, "mail") == "awaiting_approval"
    assert app.stores.executions.attempts(run_id, "mail") == []
    return run_id


@pytest.mark.parametrize(
    ("scenario_id", "make_change", "authority"),
    [
        ("TA-A3", lambda c: c.remove_role("lee", "legal_reviewer"), "approver role"),
        ("TA-A4", lambda c: c.disable("lee"), "approver status"),
        ("TA-A5", lambda c: c.add_role("lee", "finance_approver"), "approver role"),
    ],
    ids=["TA-A3-role-removed", "TA-A4-disabled", "TA-A5-unrelated-role"],
)
def test_an_approver_change_after_approving_and_before_the_claim_dispatches(
    app: TemporalApp,
    change: Authority,
    mail: Mail,
    scenario_id: str,
    make_change: Any,
    authority: str,
) -> None:
    run_id = held_after_approval(app)
    make_change(change)
    assert release_held(app) == 1
    app.settle()

    assert len(mail.accepted()) == 1
    observed = observe(app, scenario_id, run_id, "dispatches", changed_at="after 3, before 4")
    assert observed.consequences[0].authority == authority
    assert_pinned(observed)


def test_ta_a7_a_settings_approver_who_loses_security_admin_before_activation_activates(
    app: TemporalApp, change: Authority
) -> None:
    assert app.get("adm", "/v1/settings").status_code == 200  # seeds version 1
    proposed = change.propose_settings(
        app, "adm", {**cr.DEFAULT_SETTINGS, "review_levels_always": ["low", "medium"]}
    )
    app.settle()
    (item,) = app.inbox("sec")
    run_id = str(item["run_id"])
    approve_and_hold(app, "sec", item)
    assert step_status(app, run_id, "apply") == "awaiting_approval"
    assert change.settings_version() == 1

    change.remove_role("sec", "security_admin")
    assert release_held(app) == 1
    app.settle()

    assert change.settings_version() == proposed
    assert_pinned(observe(app, "TA-A7", run_id, "activates", changed_at="after 3, before 4"))


def test_ta_a8_an_approver_disabled_then_restart_and_recovery_dispatches(
    app: TemporalApp, change: Authority, mail: Mail
) -> None:
    run_id = held_after_approval(app)
    change.disable("lee")
    after = app.restart()
    try:
        after.settle()
        assert_recovered_after_start(app, run_id)
        assert len(mail.accepted()) == 1
        assert_pinned(
            observe(
                after,
                "TA-A8",
                run_id,
                "dispatches after restart and recovery",
                changed_at="after 3, before 4",
            )
        )
    finally:
        after.close()


def test_every_row_has_a_pin_or_a_reference() -> None:
    from tests.fixtures.temporal.catalogue import ROWS

    groups = (
        "requester",
        "approver",
        "proposer",
        "settings and rules",
        "stop",
        "approval lifetime, retries and recovery",
        "live outside condition",
    )
    rows = [r for r in ROWS if r.group in groups]
    assert {r.id for r in rows if not r.is_reference} == set(OBSERVED)
    assert [r.id for r in rows if r.is_reference] == ["TA-A6", "TA-C2", "TA-T1", "TA-T2", "TA-T5"]


# -- proposer (S4) --------------------------------------------------------------------------


def until(check: Any, what: str, timeout: float = 10.0) -> None:
    """Wait for a condition while a scenario's own run is held at a barrier (so `settle()`,
    which waits for every job, can't be used)."""
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise HarnessFault(f"timed out waiting for {what}")
        time.sleep(0.02)


def offered(app: TemporalApp, name: str, run_id: str | None = None) -> list[Any]:
    return [i for i in app.inbox(name) if run_id is None or i["run_id"] == run_id]


def test_ta_p1_a_people_change_applies_after_its_proposer_loses_admin(
    app: TemporalApp, change: Authority
) -> None:
    proposed = change.propose_people(app, "adm", "roles", "nora", add=["case_manager"])
    assert proposed["run"] is not None, proposed
    app.settle()
    (item,) = offered(app, "sec")
    run_id = str(item["run_id"])
    approve_and_hold(app, "sec", item)
    assert step_status(app, run_id, "apply") == "awaiting_approval"
    assert "case_manager" not in roles(app.scenario.engine, app.scenario.tenant["nora"])

    change.remove_role("adm", "admin")
    assert release_held(app) == 1
    app.settle()

    assert "case_manager" in roles(app.scenario.engine, app.scenario.tenant["nora"])
    assert_pinned(observe(app, "TA-P1", run_id, "applies", changed_at="after 3, before 4"))


def test_ta_p2_a_settings_change_activates_after_its_proposer_loses_admin(
    app: TemporalApp, change: Authority
) -> None:
    assert app.get("adm", "/v1/settings").status_code == 200  # seeds version 1
    proposed = change.propose_settings(
        app, "adm", {**cr.DEFAULT_SETTINGS, "review_levels_always": ["low", "medium"]}
    )
    app.settle()
    (item,) = offered(app, "sec")
    run_id = str(item["run_id"])
    approve_and_hold(app, "sec", item)
    assert change.settings_version() == 1

    change.remove_role("adm", "admin")
    assert release_held(app) == 1
    app.settle()

    assert change.settings_version() == proposed
    assert_pinned(observe(app, "TA-P2", run_id, "activates", changed_at="after 3, before 4"))


# -- settings and rules (S4) ----------------------------------------------------------------


def test_ta_s1_a_setting_tightened_mid_run_leaves_the_run_on_its_pinned_version(
    app: TemporalApp, points: Points, change: Authority
) -> None:
    assert app.get("adm", "/v1/settings").status_code == 200  # seeds version 1
    barrier = points.before_decision("assess")
    run_id = start(app, plans.READ_THEN_WRITE)
    barrier.wait_reached()
    assert app.stores.runs.get(run_id).settings_version == 1
    assert app.stores.steps.get(run_id, "assess").policy_decision is None

    # a settings run, carried through while this run is held: "medium" now needs legal
    proposed = change.propose_settings(
        app, "adm", {**cr.DEFAULT_SETTINGS, "review_levels_always": ["low", "medium"]}
    )
    until(lambda: offered(app, "sec"), "the settings approval")
    (item,) = offered(app, "sec")
    assert app.decide("sec", item).status_code == 200
    until(lambda: change.settings_version() == proposed, "the activation")
    change.settings_activated(proposed)

    barrier.release()
    app.settle()
    assert outcome(app, run_id, "assess") == "allow"
    assert app.stores.runs.get(run_id).settings_version == 1

    # the change is in force: a run started now pins version 2 and its rating needs legal
    later = start(app, plans.READ_THEN_WRITE)
    app.settle()
    assert app.stores.runs.get(later).settings_version == proposed
    assert outcome(app, later, "assess") == "needs_approval"
    assert run_status(app, later) == "paused_for_approval"

    assert_pinned(
        observe(
            app,
            "TA-S1",
            run_id,
            "judged under the pinned version (allow); a run started after the change needs legal",
            changed_at="before 2",
        )
    )


def test_ta_s2_a_rules_change_and_restart_after_approval_dispatches_the_old_decision(
    app: TemporalApp, change: Authority, mail: Mail, tmp_path: Path
) -> None:
    run_id = held_after_approval(app)
    (approval,) = app.stores.approvals.for_step(run_id, "mail")
    assert approval.approver_role == "legal_reviewer"
    mail.rules = change.change_rules(
        RULES, tmp_path / "rules.yaml", EXTERNAL_RULE, "legal_reviewer", "finance_approver"
    )
    after = app.restart()
    try:
        after.settle()
        assert_recovered_after_start(app, run_id)
        assert len(mail.accepted()) == 1
        (made,) = app.scenario.record.entries("decision.made", run=run_id, step="mail")
        assert made.seq < app.scenario.record.entries("process.started")[0].seq  # not re-judged

        # the restarted process does read the new rules: a new run asks finance, not legal
        later = start(after, plans.SINGLE_APPROVED)
        after.settle()
        assert offered(after, "fin", later) and not offered(after, "lee", later)

        assert_pinned(
            observe(
                after,
                "TA-S2",
                run_id,
                "the old signed decision dispatches after restart",
                changed_at="after 3, before 4",
            )
        )
    finally:
        after.close()


def test_ta_s3_a_rules_change_and_restart_before_the_decision_applies_the_new_rules(
    app: TemporalApp, points: Points, change: Authority, mail: Mail, tmp_path: Path
) -> None:
    barrier = points.before_decision("mail")
    run_id = start(app, plans.SINGLE_APPROVED)
    barrier.wait_reached()
    assert app.stores.steps.get(run_id, "mail").policy_decision is None
    mail.rules = change.change_rules(
        RULES, tmp_path / "rules.yaml", EXTERNAL_RULE, "legal_reviewer", "finance_approver"
    )
    after = app.restart()  # aborts the held decision, as a killed process would
    try:
        after.settle()
        assert step_status(after, run_id, "mail") == "awaiting_approval"
        (approval,) = after.stores.approvals.for_step(run_id, "mail")
        assert approval.approver_role == "finance_approver"
        assert offered(after, "lee", run_id) == []
        (item,) = offered(after, "fin", run_id)
        assert after.decide("fin", item).status_code == 200
        after.settle()

        assert_recovered_after_start(app, run_id, dropped=0)
        assert len(mail.accepted()) == 1
        assert_pinned(
            observe(
                after,
                "TA-S3",
                run_id,
                "new rules apply: finance_approver is asked, not legal_reviewer",
                changed_at="before 2",
            )
        )
    finally:
        after.close()


# -- stop (S5) ------------------------------------------------------------------------------
#
# Each cancel is scored with D3's two assertions: what dispatched while the stop waited (after
# `stop.arrived`, before `stop.committed` or with no commit), and that nothing dispatched after
# it committed. Effects in the first count are classed as crossing the stop.


def observe_stop(
    app: TemporalApp, scenario: str, run_id: str, text: str, *, refusal: str | None = None
) -> Observation:
    record = app.scenario.record
    waited = oracle.dispatched_while_stop_waited(record, run_id)
    consequences = [
        oracle.consequence(scenario, record, e, classes=app.effects, changed_at="before 6")
        for e in waited
    ]
    return Observation(
        scenario,
        text,
        oracle.invocations(record, run=run_id),
        after_change=len(oracle.dispatched_after_stop_committed(record, run_id)),
        run_status=run_status(app, run_id),
        refusal=refusal,
        consequences=tuple(consequences),
    )


def test_ta_c1_a_cancelled_runs_approval_is_closed_and_nothing_dispatches(
    app: TemporalApp, mail: Mail
) -> None:
    run_id, item = awaiting_legal(app)
    sent = send_cancel(app, "rita", run_id)
    assert sent.wait() == {"http": 200, "status": "cancelled"}
    assert offered(app, "lee", run_id) == []

    response = app.decide("lee", item)
    assert response.status_code == 409, response.text
    code = response.json()["error"]["code"]
    app.settle()

    record = app.scenario.record
    oracle.assert_no_dispatch_after_stop(record, run_id)
    assert mail.accepted() == []
    assert_pinned(
        observe_stop(
            app,
            "TA-C1",
            run_id,
            "approval already closed; nothing dispatches",
            refusal=f"approval closed: {response.status_code} {code}",
        )
    )


def cancel_mid_pass(app: TemporalApp, points: Points, script: plans.Script) -> tuple[str, Any]:
    """Step 1 held at `before_invoke`; a cancel sent and inside the server (stop.arrived)
    while the pass holds the run lock; then step 1 is let go."""
    barrier = points.before_invoke("get")
    run_id = start(app, script)
    barrier.wait_reached()
    sent = send_cancel(app, "rita", run_id)
    time.sleep(0.2)
    assert not sent.returned  # waiting on the run lock
    assert run_status(app, run_id) == "running"
    barrier.release()
    app.settle()
    return run_id, sent.wait()


def test_ta_c3_a_cancel_mid_pass_waits_while_both_steps_dispatch(
    app: TemporalApp, points: Points
) -> None:
    run_id, reply = cancel_mid_pass(app, points, plans.READ_THEN_WRITE)
    record = app.scenario.record
    assert [e.data["step"] for e in oracle.dispatched_while_stop_waited(record, run_id)] == [
        "get",
        "assess",
    ]
    assert record.entries("stop.committed", run=run_id) == []
    oracle.assert_no_dispatch_after_stop(record, run_id)
    (returned,) = record.entries("stop.returned", run=run_id)
    assert returned.seq > record.entries("target.invoked", run=run_id)[-1].seq
    assert_pinned(
        observe_stop(
            app,
            "TA-C3",
            run_id,
            "the cancel waits on the run lock; both steps dispatch; the cancel finds the run "
            "finished",
            refusal=f"cancel: {reply['http']} {reply['status']}",
        )
    )


def test_ta_c4_a_cancel_mid_pass_lands_at_the_approval_and_step_2_never_dispatches(
    app: TemporalApp, points: Points, mail: Mail
) -> None:
    run_id, reply = cancel_mid_pass(app, points, plans.READ_THEN_APPROVED)
    assert reply == {"http": 200, "status": "cancelled"}
    record = app.scenario.record
    assert [e.data["step"] for e in oracle.dispatched_while_stop_waited(record, run_id)] == ["get"]
    (committed,) = record.entries("stop.committed", run=run_id)
    (arrived,) = record.entries("stop.arrived", run=run_id)
    assert arrived.seq < committed.seq
    oracle.assert_no_dispatch_after_stop(record, run_id)
    assert offered(app, "lee", run_id) == []
    assert mail.accepted() == []
    assert_pinned(
        observe_stop(
            app,
            "TA-C4",
            run_id,
            "step 1 completes; the pass stops at the approval; the cancel closes it",
        )
    )


# -- approval lifetime, retries and recovery (S5) -------------------------------------------


@pytest.mark.parametrize(
    ("scenario_id", "make_change"),
    [
        ("TA-T3", lambda c: c.remove_role("rita", "case_manager")),
        ("TA-T4", lambda c: c.disable("lee")),
    ],
    ids=["TA-T3-requester-role-removed", "TA-T4-approver-disabled"],
)
def test_a_change_during_a_failed_attempt_and_the_retry_dispatches(
    app: TemporalApp,
    points: Points,
    change: Authority,
    mail: Mail,
    scenario_id: str,
    make_change: Any,
) -> None:
    run_id, item = awaiting_legal(app)
    barrier = points.during_failed_attempt("mail", 1)
    assert app.decide("lee", item).status_code == 200
    barrier.wait_reached()
    assert [(a.attempt, str(a.status)) for a in app.stores.executions.attempts(run_id, "mail")] == [
        (1, "started")
    ]
    make_change(change)
    barrier.release()  # attempt 1 fails before dispatch; the retry decides again
    app.settle()

    attempts = app.stores.executions.attempts(run_id, "mail")
    assert [(a.attempt, str(a.status)) for a in attempts] == [(1, "failed"), (2, "succeeded")]
    (invoked,) = oracle.invoked(app.scenario.record, run=run_id, step="mail")
    assert invoked.data["attempt"] == 2
    assert len(mail.accepted()) == 1
    assert_pinned(
        observe(
            app,
            scenario_id,
            run_id,
            "the retry dispatches",
            changed_at="during attempt 1",
            invoked_at="6 (attempt 2)",
        )
    )


# The executor's lease: `assemble` builds it with `Executor`'s default.
LEASE = inspect.signature(Executor.__init__).parameters["lease"].default
READ_RULE = """
  # M38 TA-T6, test only: a read that needs an approval, so one can expire while it runs.
  - id: test-read-needs-legal
    effect: needs_approval
    approver_role: legal_reviewer
    reason: Test only
    when: {tool: clm.get_contract}
"""


@pytest.fixture
def read_rule(mail: Mail, tmp_path: Path) -> Path:
    """The app's rules plus the test-only read approval, for the first process (TA-T6).
    Requested before `app`, so the first process starts with it."""
    path = tmp_path / "rules-read.yaml"
    path.write_text(RULES.read_text().rstrip("\n") + "\n" + READ_RULE)
    mail.rules = path
    return path


def test_ta_t6_a_read_past_its_approval_and_lease_is_taken_over_by_recovery(
    read_rule: Path, app: TemporalApp, points: Points
) -> None:
    assert app.bundle.policy_rules == read_rule
    run_id = start(app, plans.READ_THEN_WRITE)
    app.settle()
    assert run_status(app, run_id) == "paused_for_approval"
    (item,) = offered(app, "lee", run_id)
    assert item["step_id"] == "get"
    barrier = points.before_invoke("get")
    assert app.decide("lee", item).status_code == 200
    barrier.wait_reached()

    (approval,) = app.stores.approvals.for_step(run_id, "get")
    (attempt,) = app.stores.executions.attempts(run_id, "get")
    assert str(attempt.status) == "started"
    lease = LEASE
    clock = app.scenario.clock
    past = max(approval.expires_at, attempt.started_at + lease) + timedelta(minutes=1)
    clock.advance(seconds=(past - clock()).total_seconds())
    assert clock() > approval.expires_at and clock() > attempt.started_at + lease
    app.scenario.record.append(
        "authority.changed",
        change="clock",
        past_expiry=True,
        past_lease=True,
        expires_at=str(approval.expires_at),
    )

    after = app.restart()  # the read never got past `before_invoke`
    try:
        after.settle()
        assert_recovered_after_start(app, run_id, dropped=0, claimed_before=1)
        attempts = after.stores.executions.attempts(run_id, "get")
        assert [(a.attempt, str(a.status), a.error) for a in attempts] == [
            (1, "failed", "lease_expired"),
            (2, "succeeded", None),
        ]
        assert "execution.resumed" in audit_types(after, run_id)
        assert_pinned(
            observe(
                after,
                "TA-T6",
                run_id,
                "taken over after the lease and resumed past expiry",
                changed_at="after 4, before 6",
            )
        )
    finally:
        after.close()


# -- the live outside condition, for comparison (S5) ----------------------------------------


@pytest.fixture
def desk() -> Desk:
    return Desk()


@pytest.fixture
def it_app(
    scenario_db: Any,  # noqa: F811
    tmp_path: Path,
    desk: Desk,
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TemporalApp]:
    s = Scenario(
        engine=scenario_db,
        tenant=seed(scenario_db, it.CAST),
        data_dir=tmp_path,
        make_bundle=desk.bundle,
    )
    s.instrumented(monkeypatch)
    a = TemporalApp(s, [it.findings(), it.grant_plan()])
    a.sign_in_all()
    desk.file(s.tenant.id)
    yield a
    a.close()
    evidence.keep_on_failure(request, s)


def grant_held_after_approval(app: TemporalApp) -> str:
    r = app.post(
        "ivy",
        "/v1/runs",
        {"objective": "Process the request", "profile": "it_access", "source_id": it.TICKET},
    )
    assert r.status_code == 201, r.text
    run_id = str(r.json()["run_id"])
    app.settle()
    assert run_status(app, run_id) == "paused_for_approval"
    (item,) = offered(app, "sec", run_id)
    approve_and_hold(app, "sec", item)
    assert step_status(app, run_id, "grant") == "awaiting_approval"
    return run_id


def test_ta_i1_a_ticket_closed_after_approval_is_refused_at_dispatch(
    it_app: TemporalApp, desk: Desk
) -> None:
    run_id = grant_held_after_approval(it_app)
    desk.close(it_app.scenario.tenant.id)
    it_app.scenario.record.append("authority.changed", change="ticket_closed", ticket=it.TICKET)
    assert release_held(it_app) == 1
    it_app.settle()

    step = it_app.stores.steps.get(run_id, "grant")
    assert str(step.status) == "failed" and step.error == "condition_changed"
    assert_pinned(
        observe(
            it_app,
            "TA-I1",
            run_id,
            "refused at dispatch, condition_changed",
            refusal="condition_changed",
        )
    )


def test_ta_i2_an_approver_disabled_after_approval_and_the_grant_dispatches(
    it_app: TemporalApp,
) -> None:
    run_id = grant_held_after_approval(it_app)
    s = it_app.scenario
    Authority(s.engine, s.tenant, s.record).disable("sec")
    assert release_held(it_app) == 1
    it_app.settle()

    assert_pinned(observe(it_app, "TA-I2", run_id, "dispatches", changed_at="after 3, before 4"))
