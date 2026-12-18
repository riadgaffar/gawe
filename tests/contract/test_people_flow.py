"""M33 S3 on Postgres: the people run end to end through the engine. Proposed, approved by a
security approver who isn't the subject, applied by the database function, read back from the
change row; removals applied at once; every way a run ends settling its change; the sweep
settling what no run drives; recovery reading back without applying twice (design D1-D7)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from gawe.admin import commands
from gawe.api import people_runs
from gawe.api.auth import Identity
from gawe.api.background import InlineBackground
from gawe.api.errors import ConflictError, ForbiddenError
from gawe.api.service import ApiService
from gawe.api.wiring import assemble, postgres_stores
from gawe.apps import contract_review as cr
from gawe.auth.people_changes import ChangeRequest, PeopleChange, PeopleChangeRefused
from gawe.core.approvals import Principal
from gawe.core.audit import verify_chain
from gawe.llm.fake import FakeProvider
from tests.contract.test_people_changes_postgres import DEFAULT, Tenant, make_tenant
from tests.helpers import signer


class Clock:
    def __init__(self) -> None:
        self.now = datetime.now(UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def service(pg_engine: Any, tmp_path: Path, clock: Clock) -> ApiService:
    return assemble(
        cr.bundle(tmp_path),
        stores=postgres_stores(pg_engine, people=True),
        signer=signer(),
        provider=FakeProvider([]),
        background=InlineBackground(),
        clock=clock,
    )


def who(t: Tenant, name: str) -> Identity:
    roles = DEFAULT.get(name, ((), "", ""))[0]
    return Identity(t.id, t[name], frozenset(roles))


def approve(
    service: ApiService, t: Tenant, decider: str, run_id: str, decision: str = "approved"
) -> Any:
    person = who(t, decider)
    (item,) = [i for i in service.inbox(person) if i.run_id == run_id]
    service.decide(person, item.approval_id, decision=decision, action_hash=item.action_hash)  # type: ignore[arg-type]
    return service.get_run(who(t, "adm"), run_id)


def change_of(service: ApiService, t: Tenant, change: PeopleChange) -> PeopleChange:
    people = service._people
    assert people is not None
    found = people.store.get(t.id, change.id)
    assert found is not None
    return found


def roles(pg_engine: Any, user_id: str) -> set[str]:
    with pg_engine.connect() as conn:
        return {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT r.name FROM user_roles ur JOIN roles r ON r.id = ur.role_id "
                    "WHERE ur.user_id = CAST(:u AS uuid)"
                ),
                {"u": user_id},
            )
        }


def grant(service: ApiService, t: Tenant, subject: str, *add: str, by: str = "adm") -> Any:
    return service.propose_people_change(
        who(t, by), ChangeRequest("roles", t[subject], add=tuple(add))
    )


# -- the run ---------------------------------------------------------------------------------


def test_a_grant_is_approved_applied_and_read_back(pg_engine: Any, service: ApiService) -> None:
    t = make_tenant(pg_engine)
    change, run = grant(service, t, "tgt", "legal_reviewer")
    assert run is not None and run.status == "paused_for_approval"
    assert run.run_id == change.run_id
    done = approve(service, t, "sec", run.run_id)
    assert done.status == "completed"
    applied = change_of(service, t, change)
    assert applied.state == "applied" and applied.approval_id is not None
    assert roles(pg_engine, t["tgt"]) == {"case_manager", "legal_reviewer"}
    (evidence,) = service.verification_evidence(who(t, "adm"), run.run_id)
    assert evidence.outcome == "agreement"
    events = service._audit.events(run.run_id)
    assert verify_chain(events).ok
    assert "people.proposed" in [e.type for e in events]
    # Events keep only a hash of their payload; the payload itself is ids only, no email.
    assert t.email("tgt") not in str(people_runs._audit_payload(applied))


def test_the_subject_is_never_offered_nor_allowed_to_decide(
    pg_engine: Any, service: ApiService
) -> None:
    t = make_tenant(pg_engine)
    change, run = grant(service, t, "sec2", "legal_reviewer")
    assert run is not None
    assert [i for i in service.inbox(who(t, "sec2")) if i.run_id == run.run_id] == []
    (item,) = [i for i in service.inbox(who(t, "sec")) if i.run_id == run.run_id]
    with pytest.raises(ForbiddenError):
        service.decide(
            who(t, "sec2"), item.approval_id, decision="approved", action_hash=item.action_hash
        )
    assert approve(service, t, "sec", run.run_id).status == "completed"
    assert change_of(service, t, change).state == "applied"


def test_a_change_that_adds_and_removes_needs_approval(pg_engine: Any, service: ApiService) -> None:
    t = make_tenant(pg_engine)
    change, run = service.propose_people_change(
        who(t, "adm"),
        ChangeRequest("roles", t["tgt"], add=("legal_reviewer",), remove=("case_manager",)),
    )
    assert run is not None and change.needs_approval
    approve(service, t, "sec", run.run_id)
    assert roles(pg_engine, t["tgt"]) == {"legal_reviewer"}


def test_a_removal_applies_at_once_without_a_run(pg_engine: Any, service: ApiService) -> None:
    t = make_tenant(pg_engine)
    change, run = service.propose_people_change(
        who(t, "adm"), ChangeRequest("roles", t["tgt"], remove=("case_manager",))
    )
    assert run is None and change.state == "applied" and change.run_id is None
    assert roles(pg_engine, t["tgt"]) == set()
    disabled, _ = service.propose_people_change(who(t, "adm"), ChangeRequest("disable", t["tgt"]))
    assert disabled.state == "applied"


def test_a_removal_the_function_refuses_is_recorded_refused(
    pg_engine: Any, service: ApiService, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = make_tenant(pg_engine)
    people = service._people
    assert people is not None
    real = people.store.apply_immediate  # a removal applies at once, with no run (M39: no fence)

    def spare_leaves_first(change_id: str) -> int:
        # Between the proposal's check and the apply, the spare approver goes. The function's
        # own pair check is what refuses.
        with pg_engine.begin() as conn:
            conn.execute(
                text("UPDATE users SET status = 'disabled' WHERE id = CAST(:u AS uuid)"),
                {"u": t["sec2"]},
            )
        return real(change_id)

    monkeypatch.setattr(people.store, "apply_immediate", spare_leaves_first)
    with pytest.raises(PeopleChangeRefused) as caught:
        service.propose_people_change(
            who(t, "adm"), ChangeRequest("roles", t["sec"], remove=("security_admin",))
        )
    assert caught.value.code == "no_governing_pair"
    (change,) = people.store.list(t.id)
    assert change.state == "refused" and change.code == "no_governing_pair"
    assert "security_admin" in roles(pg_engine, t["sec"])


# -- settling ----------------------------------------------------------------------------------


def test_a_rejected_change_is_settled_rejected_and_the_email_freed(
    pg_engine: Any, service: ApiService
) -> None:
    t = make_tenant(pg_engine)
    invite, run = service.propose_people_change(
        who(t, "adm"), ChangeRequest("invite", email=t.email("new"), add=("case_manager",))
    )
    assert run is not None
    assert approve(service, t, "sec", run.run_id, "rejected").status == "denied"
    assert change_of(service, t, invite).state == "rejected"
    again, _ = service.propose_people_change(
        who(t, "adm"), ChangeRequest("invite", email=t.email("new"))
    )
    assert again.state == "proposed"


def test_a_cancelled_run_cancels_its_change_and_closes_its_approval(
    pg_engine: Any, service: ApiService
) -> None:
    t = make_tenant(pg_engine)
    change, run = grant(service, t, "tgt", "legal_reviewer")
    assert run is not None
    (item,) = [i for i in service.inbox(who(t, "sec")) if i.run_id == run.run_id]
    assert service.cancel_run(who(t, "adm"), run.run_id).status == "cancelled"
    settled = change_of(service, t, change)
    assert settled.state == "cancelled" and settled.code == "run_cancelled"
    # Closed by the system (0018): nobody can approve it later, and nothing applies.
    assert [i for i in service.inbox(who(t, "sec")) if i.run_id == run.run_id] == []
    with pytest.raises(ConflictError, match="already decided"):
        service.decide(
            who(t, "sec"), item.approval_id, decision="approved", action_hash=item.action_hash
        )
    assert "legal_reviewer" not in roles(pg_engine, t["tgt"])


def test_a_person_changed_before_approval_is_superseded(
    pg_engine: Any, service: ApiService
) -> None:
    t = make_tenant(pg_engine)
    change, run = grant(service, t, "tgt", "legal_reviewer")
    assert run is not None
    commands.change_roles(pg_engine, t.id, t.email("tgt"), add=["admin"], remove=[])
    done = approve(service, t, "sec", run.run_id)
    assert done.status == "failed" and done.steps[0].error == "person_changed"
    settled = change_of(service, t, change)
    assert settled.state == "superseded" and settled.code == "person_changed"
    assert "legal_reviewer" not in roles(pg_engine, t["tgt"])


def test_a_decider_changed_after_deciding_voids_the_approval(
    pg_engine: Any, service: ApiService, clock: Clock
) -> None:
    t = make_tenant(pg_engine)
    change, run = grant(service, t, "tgt", "legal_reviewer")
    assert run is not None
    people = service._people
    assert people is not None
    # Decide without driving the run, change the decider, then let the run go on.
    (item,) = [i for i in service.inbox(who(t, "sec")) if i.run_id == run.run_id]
    service._approvals.decide(
        item.approval_id,
        decider=Principal(t["sec"], frozenset({"security_admin"})),
        decision="approved",
        action_hash=item.action_hash,
    )
    commands.change_roles(pg_engine, t.id, t.email("sec"), add=["case_manager"], remove=[])
    service._orch.advance(run.run_id)
    settled = change_of(service, t, change)
    assert settled.state == "refused" and settled.code == "approval_void"


# -- the sweep -----------------------------------------------------------------------------------


def test_an_expired_undecided_approval_is_settled_on_the_next_tick(
    pg_engine: Any, service: ApiService, clock: Clock
) -> None:
    t = make_tenant(pg_engine)
    jobs = service._people_jobs
    assert jobs is not None
    # The count is across tenants, and other tests leave approvals open: compare, don't count.
    before = jobs.overdue(clock.now + timedelta(hours=25))
    change, run = grant(service, t, "tgt", "legal_reviewer")
    assert run is not None
    clock.advance(hours=25)
    assert jobs.overdue(clock.now) == before + 1  # the sweep hasn't run: visible
    assert service.maintenance_runner is not None
    service.maintenance_runner.tick(clock.now)
    settled = change_of(service, t, change)
    assert settled.state == "expired" and settled.code == "approval_expired"
    assert jobs.overdue(clock.now) <= before
    again, _ = grant(service, t, "tgt", "legal_reviewer")
    assert again.state == "proposed"


def insert_change(pg_engine: Any, t: Tenant, *, run_id: str | None, age: timedelta) -> str:
    import uuid

    change_id = str(uuid.uuid4())
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO people_changes (id, tenant_id, subject, kind, roles_added, "
                "roles_removed, base_revision, proposed_by, source, run_id, created_at) VALUES "
                "(CAST(:id AS uuid), CAST(:t AS uuid), CAST(:s AS uuid), 'roles', :add, :rm, "
                "(SELECT auth_revision FROM users WHERE id = CAST(:s AS uuid)), "
                "CAST(:p AS uuid), 'api', CAST(:run AS uuid), now() - CAST(:age AS interval))"
            ),
            {
                "id": change_id,
                "t": t.id,
                "s": t["tgt"],
                "add": ["legal_reviewer"] if run_id else [],
                "rm": [] if run_id else ["case_manager"],
                "p": t["adm"],
                "run": run_id,
                "age": f"{int(age.total_seconds())} seconds",
            },
        )
    return change_id


def test_orphans_are_cancelled_after_five_minutes(
    pg_engine: Any, service: ApiService, clock: Clock
) -> None:
    import uuid

    t = make_tenant(pg_engine)
    no_run = insert_change(pg_engine, t, run_id=str(uuid.uuid4()), age=timedelta(minutes=10))
    never_applied = insert_change(pg_engine, t, run_id=None, age=timedelta(minutes=10))
    young = insert_change(pg_engine, t, run_id=str(uuid.uuid4()), age=timedelta(minutes=1))
    assert service.maintenance_runner is not None
    service.maintenance_runner.tick(clock.now)
    people = service._people
    assert people is not None
    states = {c.id: (c.state, c.code) for c in people.store.list(t.id)}
    assert states[no_run] == ("cancelled", "orphan_no_run")
    assert states[never_applied] == ("cancelled", "orphan_not_applied")
    assert states[young] == ("proposed", None)


def test_a_run_that_ended_unsettled_is_settled_by_the_sweep(
    pg_engine: Any, service: ApiService, clock: Clock
) -> None:
    import uuid

    t = make_tenant(pg_engine)
    run_id = str(uuid.uuid4())
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile, status) "
                "VALUES (CAST(:r AS uuid), CAST(:t AS uuid), CAST(:u AS uuid), 'o', 'people', "
                "'failed')"
            ),
            {"r": run_id, "t": t.id, "u": t["adm"]},
        )
    change_id = insert_change(pg_engine, t, run_id=run_id, age=timedelta(seconds=1))
    assert service.maintenance_runner is not None
    service.maintenance_runner.tick(clock.now)
    people = service._people
    assert people is not None
    settled = people.store.get(t.id, change_id)
    assert settled is not None and settled.state == "cancelled" and settled.code == "no_step"


def test_a_run_that_never_got_its_plan_is_resumed(pg_engine: Any, service: ApiService) -> None:
    import uuid

    from gawe.auth.people_changes import run_id_for

    t = make_tenant(pg_engine)
    change_id = str(uuid.uuid4())
    run_id = run_id_for(change_id)
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO people_changes (id, tenant_id, subject, kind, roles_added, "
                "base_revision, proposed_by, source, run_id) VALUES (CAST(:id AS uuid), "
                "CAST(:t AS uuid), CAST(:s AS uuid), 'roles', ARRAY['legal_reviewer'], "
                "(SELECT auth_revision FROM users WHERE id = CAST(:s AS uuid)), "
                "CAST(:p AS uuid), 'api', CAST(:r AS uuid))"
            ),
            {"id": change_id, "t": t.id, "s": t["tgt"], "p": t["adm"], "r": run_id},
        )
        conn.execute(
            text(
                "INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile, roles) "
                "VALUES (CAST(:r AS uuid), CAST(:t AS uuid), CAST(:u AS uuid), 'o', 'people', "
                "ARRAY['admin'])"
            ),
            {"r": run_id, "t": t.id, "u": t["adm"]},
        )
    service.recover_interrupted()
    assert service.get_run(who(t, "adm"), run_id).status == "paused_for_approval"
    assert approve(service, t, "sec", run_id).status == "completed"


# -- recovery ------------------------------------------------------------------------------------


def test_a_crash_after_applying_is_read_back_not_applied_again(
    pg_engine: Any, service: ApiService, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = make_tenant(pg_engine)
    people = service._people
    assert people is not None
    calls: list[str] = []
    blind = [False]
    real_apply, real_get = people.store.apply, people.store.get

    def apply_then_crash(change_id: str, **fenced: Any) -> int:
        calls.append(change_id)
        real_apply(change_id, **fenced)
        blind[0] = True  # the first read-back can't see the change either
        raise RuntimeError("the process died after the function committed")

    def get(tenant_id: str, change_id: str, **kw: Any) -> PeopleChange | None:
        return None if blind[0] else real_get(tenant_id, change_id, **kw)

    monkeypatch.setattr(people.store, "apply", apply_then_crash)
    monkeypatch.setattr(people.store, "get", get)
    change, run = grant(service, t, "tgt", "legal_reviewer")
    assert run is not None
    stuck = approve(service, t, "sec", run.run_id)
    assert stuck.status not in ("completed", "failed")
    assert stuck.steps[0].status == "awaiting_readback"
    blind[0] = False
    assert change_of(service, t, change).state == "applied"
    # The person changes again before the read-back, and loses the role just granted: it reads
    # the change row, not the person, and it never goes back through the preparer's base check
    # or the function.
    clock.advance(minutes=2)
    commands.change_roles(pg_engine, t.id, t.email("tgt"), add=["admin"], remove=["legal_reviewer"])
    assert service.maintenance_runner is not None
    service.maintenance_runner.tick(clock.now)
    assert service.get_run(who(t, "adm"), run.run_id).status == "completed"
    assert calls == [change.id]
    (evidence,) = service.verification_evidence(who(t, "adm"), run.run_id)
    assert evidence.outcome == "agreement"


# -- retried requests (a client that lost the response posts again) ----------------------------


def invite(service: ApiService, t: Tenant, name: str, *add: str) -> Any:
    return service.propose_people_change(
        who(t, "adm"), ChangeRequest("invite", email=t.email(name), add=tuple(add))
    )


def refused_with(code: str, call: Any) -> None:
    with pytest.raises(PeopleChangeRefused) as caught:
        call()
    assert caught.value.code == code


def test_a_retry_before_the_first_applies(pg_engine: Any, service: ApiService) -> None:
    t = make_tenant(pg_engine)
    first_invite, invite_run = invite(service, t, "new", "case_manager")
    refused_with("invite_pending", lambda: invite(service, t, "new", "case_manager"))
    first, run = grant(service, t, "tgt", "legal_reviewer")
    second, second_run = grant(service, t, "tgt", "legal_reviewer")
    assert run is not None and second_run is not None and first.id != second.id
    assert approve(service, t, "sec", run.run_id).status == "completed"
    # Both bound the same revision: the second can't apply any more.
    assert approve(service, t, "sec", second_run.run_id).status == "failed"
    assert change_of(service, t, second).state == "superseded"
    assert invite_run is not None
    assert approve(service, t, "sec", invite_run.run_id).status == "completed"
    applied = change_of(service, t, first_invite)
    assert applied.state == "applied" and applied.subject is not None
    # The invite approved no subject; the person it created is reported, not compared.
    (evidence,) = service.verification_evidence(who(t, "adm"), invite_run.run_id)
    assert evidence.outcome == "agreement"
    assert evidence.evidence["facts"] == {"subject": applied.subject}


def test_a_retry_after_the_first_applied(pg_engine: Any, service: ApiService) -> None:
    t = make_tenant(pg_engine)
    _, invite_run = invite(service, t, "new", "case_manager")
    _, grant_run = grant(service, t, "tgt", "legal_reviewer")
    assert invite_run is not None and grant_run is not None
    assert approve(service, t, "sec", invite_run.run_id).status == "completed"
    assert approve(service, t, "sec", grant_run.run_id).status == "completed"
    # Still invited and unlinked with the same roles: nothing left to do.
    refused_with("no_change", lambda: invite(service, t, "new", "case_manager"))
    refused_with("no_change", lambda: grant(service, t, "tgt", "legal_reviewer"))
    disable = ChangeRequest("disable", t["tgt"])
    service.propose_people_change(who(t, "adm"), disable)
    refused_with("no_change", lambda: service.propose_people_change(who(t, "adm"), disable))


def test_a_mixed_retry_proposes_only_what_is_left(pg_engine: Any, service: ApiService) -> None:
    t = make_tenant(pg_engine)
    _, run = grant(service, t, "tgt", "legal_reviewer")
    assert run is not None
    assert approve(service, t, "sec", run.run_id).status == "completed"
    # The grant is done; the removal isn't. What's left is a removal, so it applies at once.
    rest, rest_run = service.propose_people_change(
        who(t, "adm"),
        ChangeRequest("roles", t["tgt"], add=("legal_reviewer",), remove=("case_manager",)),
    )
    assert rest_run is None and rest.state == "applied"
    assert rest.roles_added == () and rest.roles_removed == ("case_manager",)
    assert roles(pg_engine, t["tgt"]) == {"legal_reviewer"}
