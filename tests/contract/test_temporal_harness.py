"""M38 S1: the harness against a real Postgres, over HTTP (plan S1).

Each scenario gets its own schema; a restart in one recovers none of another's runs. People
sign in through the test issuer and act over HTTP. Each authority change commits and moves what
it should (a person's revision, or the tenant's settings version). A restart leaves no thread of
the old process alive and recovers the scenario's unfinished run. Every scripted plan shape the
catalogue needs reaches its expected state with no change made.

Skipped unless GAWE_TEST_DATABASE_URL is set (`make test-integration`).
"""

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("jwt")

from sqlalchemy import text  # noqa: E402

from gawe.admin import commands  # noqa: E402
from gawe.api.wiring import AppBundle  # noqa: E402
from gawe.apps import contract_review as cr  # noqa: E402
from gawe.core.tenant_settings import TenantSettings  # noqa: E402
from tests.fixtures.temporal import HarnessFault, evidence, plans  # noqa: E402
from tests.fixtures.temporal.app import Scenario, TemporalApp  # noqa: E402
from tests.fixtures.temporal.db import scenario_db, scenario_engine  # noqa: E402, F401
from tests.fixtures.temporal.people import Authority, revision, roles, seed, status  # noqa: E402


def contract_review(data_dir: Path) -> AppBundle:
    # Explicit settings, so nothing in the environment changes what the scenario decides.
    settings = TenantSettings(cr.SETTINGS_SCHEMA, cr.DEFAULT_SETTINGS, None, app=cr.PROFILE_NAME)
    return cr.bundle(data_dir, settings=settings)


def new_scenario(engine: Any, data_dir: Path) -> Scenario:
    return Scenario(
        engine=engine, tenant=seed(engine), data_dir=data_dir, make_bundle=contract_review
    )


@pytest.fixture
def scenario(
    scenario_db: Any,  # noqa: F811
    tmp_path: Path,
    request: pytest.FixtureRequest,
) -> Iterator[Scenario]:
    s = new_scenario(scenario_db, tmp_path)
    yield s
    evidence.keep_on_failure(request, s)  # before the schema is dropped


@pytest.fixture
def app(scenario: Scenario) -> Iterator[TemporalApp]:
    a = TemporalApp(scenario, [])
    a.sign_in_all()
    yield a
    a.close()


def schema_of(engine: Any) -> str:
    with engine.connect() as conn:
        return str(conn.execute(text("SELECT current_schema()")).scalar_one())


def runs_in(engine: Any) -> list[str]:
    with engine.connect() as conn:
        return [str(r[0]) for r in conn.execute(text("SELECT id FROM runs"))]


def waiting_run(app: TemporalApp, script: plans.Script = plans.SINGLE_APPROVED) -> str:
    app.model.add(script.model)
    run_id = app.start_run("rita", script.document)
    app.settle()
    assert app.run("rita", run_id)["status"] == script.expect
    return run_id


# -- isolation -------------------------------------------------------------------------------


def test_each_scenario_has_its_own_schema_and_recovers_only_its_own_runs(tmp_path: Path) -> None:
    with scenario_engine() as first_db, scenario_engine() as second_db:
        assert schema_of(first_db) != schema_of(second_db)
        first = TemporalApp(new_scenario(first_db, tmp_path / "a"), [])
        first.sign_in("rita")
        left_waiting = waiting_run(first)
        first.close()

        second = TemporalApp(new_scenario(second_db, tmp_path / "b"), [])
        restarted = second.restart()
        try:
            (started,) = second.scenario.record.entries("process.started")
            assert started.data["resumed"] == []
            assert left_waiting not in runs_in(second_db) and runs_in(second_db) == []
            assert left_waiting in runs_in(first_db)
        finally:
            restarted.close()


# -- sign-in and HTTP ------------------------------------------------------------------------


def test_a_person_signed_in_over_http_starts_a_run_and_sees_it(app: TemporalApp) -> None:
    run_id = waiting_run(app)
    assert app.run("rita", run_id)["acting_user_id"] == app.scenario.tenant["rita"]
    (item,) = [i for i in app.inbox("lee") if i["run_id"] == run_id]
    assert item["tool"] == "email.send" and item["approver_role"] == "legal_reviewer"
    assert app.get("rita", "/v1/approvals").json() == []  # not hers to decide


# -- authority changes -----------------------------------------------------------------------


def test_each_person_change_commits_and_moves_the_revision(app: TemporalApp) -> None:
    s = app.scenario
    change = Authority(s.engine, s.tenant, s.record)
    lee = s.tenant["lee"]
    before = revision(s.engine, lee)
    removed = change.remove_role("lee", "legal_reviewer")
    assert removed > before and roles(s.engine, lee) == set()
    added = change.add_role("lee", "legal_reviewer")
    assert added > removed and roles(s.engine, lee) == {"legal_reviewer"}
    disabled = change.disable("lee")
    assert disabled > added and status(s.engine, lee) == "disabled"
    enabled = change.enable("lee")
    assert enabled > disabled and status(s.engine, lee) == "active"
    kinds = [(e.data["change"], e.data["revision"]) for e in s.record.entries("authority.changed")]
    assert kinds == [
        ("remove_role", removed),
        ("add_role", added),
        ("disable", disabled),
        ("enable", enabled),
    ]


def test_a_change_that_changed_nothing_is_a_harness_fault_and_is_not_recorded(
    app: TemporalApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = app.scenario
    change = Authority(s.engine, s.tenant, s.record)
    lee = s.tenant["lee"]
    before = revision(s.engine, lee)
    # a role the person already holds: nothing to grant
    with pytest.raises(HarnessFault, match="already true"):
        change.add_role("lee", "legal_reviewer")
    # a grant that commits nothing: neither the role nor the revision moves
    monkeypatch.setattr(commands, "change_roles", lambda *a, **kw: None)
    with pytest.raises(HarnessFault, match="didn't happen"):
        change.add_role("lee", "finance_approver")
    assert roles(s.engine, lee) == {"legal_reviewer"} and revision(s.engine, lee) == before
    assert s.record.entries("authority.changed") == []


def test_a_disabled_persons_next_request_gets_401(app: TemporalApp) -> None:
    s = app.scenario
    assert app.get("lee", "/v1/approvals").status_code == 200
    Authority(s.engine, s.tenant, s.record).disable("lee")
    r = app.get("lee", "/v1/approvals")
    assert r.status_code == 401


def test_a_role_removed_applies_to_the_next_request(app: TemporalApp) -> None:
    s = app.scenario
    run_id = waiting_run(app)
    assert [i for i in app.inbox("lee") if i["run_id"] == run_id]
    Authority(s.engine, s.tenant, s.record).remove_role("lee", "legal_reviewer")
    assert app.inbox("lee") == []


def test_a_settings_change_commits_and_moves_the_settings_version(app: TemporalApp) -> None:
    s = app.scenario
    change = Authority(s.engine, s.tenant, s.record)
    assert app.get("adm", "/v1/settings").status_code == 200  # seeds version 1 on first read
    before = change.settings_version()
    assert before == 1
    revisions = {name: revision(s.engine, s.tenant[name]) for name in ("rita", "adm", "sec")}
    proposed = change.propose_settings(
        app, "adm", {**cr.DEFAULT_SETTINGS, "review_levels_always": ["low", "medium"]}
    )
    assert proposed == 2
    app.settle()
    (item,) = app.inbox("sec")
    assert app.decide("sec", item).status_code == 200
    app.settle()
    assert change.settings_activated(proposed) == 2
    # nobody's revision moved: a settings change isn't a person change
    assert {n: revision(s.engine, s.tenant[n]) for n in revisions} == revisions
    (entry,) = s.record.entries("authority.changed")
    assert entry.data == {"change": "settings", "version": 2}


# -- evidence --------------------------------------------------------------------------------


def test_each_phase_report_is_kept_on_the_item(request: pytest.FixtureRequest) -> None:
    reports = request.node.stash[evidence.REPORTS]
    assert reports["setup"].passed and evidence.failed(request) is None


def test_a_failed_call_is_found_from_the_kept_reports() -> None:
    report = pytest.TestReport("t::x", ("t", 1, "x"), {}, "failed", "boom", "call")
    request = SimpleNamespace(node=SimpleNamespace(stash={evidence.REPORTS: {"call": report}}))
    assert evidence.failed(request) is report  # type: ignore[arg-type]


def test_evidence_keeps_the_record_barriers_runner_and_every_row(
    app: TemporalApp, tmp_path: Path
) -> None:
    s = app.scenario
    run_id = waiting_run(app)
    Authority(s.engine, s.tenant, s.record).remove_role("lee", "legal_reviewer")
    held = s.barriers.create("probe", deadline=0.01)
    with pytest.raises(HarnessFault):
        held.hold()  # never released: times out

    where = tmp_path / "evidence"
    evidence.write(where, s, failure="why")
    assert (where / "failure.txt").read_text() == "why"
    kinds = [json.loads(line)["kind"] for line in (where / "record.jsonl").read_text().splitlines()]
    assert kinds == ["authority.changed"]
    (probe,) = json.loads((where / "barriers.json").read_text())
    assert probe["name"] == "probe" and probe["reached"] and probe["timed_out"]
    assert not probe["released"]
    assert json.loads((where / "runner.json").read_text())["errors"] == []
    runs = json.loads((where / "tables" / "runs.json").read_text())
    assert [r["id"] for r in runs] == [run_id]
    for table in ("steps", "approvals", "audit_events", "user_roles"):
        assert (where / "tables" / f"{table}.json").exists(), table


# -- restart ---------------------------------------------------------------------------------


def test_restart_stops_the_old_process_and_recovers_the_scenarios_run(scenario: Scenario) -> None:
    held = TemporalApp(scenario, [], held=True)
    held.sign_in_all()
    held.model.add(plans.SINGLE_APPROVED.model)
    run_id = held.start_run("rita", None)
    assert held.runner.release() == 1  # plan it
    held.settle()
    (item,) = held.inbox("lee")
    assert held.decide("lee", item).status_code == 200
    assert held.runner.queued == 1  # the approval's kick waits: held after approval

    after = held.restart()
    try:
        stopped, started = (
            scenario.record.entries(k)[0] for k in ("process.stopped", "process.started")
        )
        assert stopped.seq < started.seq
        assert stopped.data["dropped"] == 1 and stopped.data["alive"] == []
        assert held.runner.alive == []
        assert started.data["resumed"] == [run_id]
        after.settle()
        assert after.run("rita", run_id)["status"] == "completed"
    finally:
        after.close()


# -- the scripted plans ----------------------------------------------------------------------


@pytest.mark.parametrize("script", plans.SHAPES, ids=lambda s: s.name)
def test_each_plan_shape_reaches_its_expected_state(app: TemporalApp, script: plans.Script) -> None:
    waiting_run(app, script)
