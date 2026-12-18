"""M33 S2 on Postgres: recording people changes, the Python checks agreeing with
`apply_people_change`, the tenant lock under races, and operator commands recording their changes
(design D4-D7). Every test makes its own tenant."""

import json
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text

from gawe.admin import commands
from gawe.auth.people_changes import (
    ENGINE_ROLES,
    ChangeRequest,
    PeopleChange,
    PeopleChangeRefused,
    needs_approval,
    propose,
    run_id_for,
)
from gawe.core.governed import Fence
from gawe.db.maintenance_store import PostgresMaintenanceStore
from gawe.db.people_changes_store import PostgresPeopleChanges, members
from tests.fixtures.fenced import OWNER, fenced_intent

GRANTABLE = sorted(ENGINE_ROLES | {"legal_reviewer"})
HASH = "c" * 64

# name -> (roles, status, kind); the default tenant has a governing pair and a spare approver.
DEFAULT: Mapping[str, tuple[tuple[str, ...], str, str]] = {
    "adm": (("admin",), "active", "person"),
    "sec": (("security_admin",), "active", "person"),
    "sec2": (("security_admin",), "active", "person"),
    "tgt": (("case_manager",), "active", "person"),
    "svc": (("case_manager",), "active", "service"),
}


@pytest.fixture
def engine(pg_engine: Any) -> Any:
    return pg_engine


@pytest.fixture
def store(engine: Any) -> PostgresPeopleChanges:
    return PostgresPeopleChanges(engine)


class Tenant:
    def __init__(self, tenant_id: str, ids: dict[str, str]) -> None:
        self.id = tenant_id
        self.ids = ids

    def __getitem__(self, name: str) -> str:
        return self.ids[name]

    def email(self, name: str) -> str:
        return f"{name}@{self.id[:8]}.test"


def apply(engine: Any, store: PostgresPeopleChanges, change_id: str) -> int:
    """Applies a change as GAWE does (M39 D6): a run-backed one under its run's write intent,
    its lease held (the fixture's), an immediate one by its id alone."""
    with engine.connect() as conn:
        run_id, exists = conn.execute(
            text(
                "SELECT CAST(c.run_id AS text), r.id IS NOT NULL FROM people_changes c "
                "LEFT JOIN runs r ON r.id = c.run_id WHERE c.id = CAST(:id AS uuid)"
            ),
            {"id": change_id},
        ).one()
    if run_id is None:
        return store.apply_immediate(change_id)
    now = datetime.now(UTC)
    if not exists:  # no run, so no step and no intent: the function says which is missing
        return store.apply(change_id, fence=Fence("0" * 64, OWNER, 0, HASH), clock=lambda: now)
    tenant = store_tenant(engine, change_id)
    fence = fenced_intent(
        PostgresMaintenanceStore(engine),
        tenant_id=tenant,
        run_id=run_id,
        now=now,
        action_hash=HASH,
        tool="gawe.people.apply",
    )
    return store.apply(change_id, fence=fence, clock=lambda: datetime.now(UTC))


def store_tenant(engine: Any, change_id: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text(
                    "SELECT CAST(tenant_id AS text) FROM people_changes "
                    "WHERE id = CAST(:id AS uuid)"
                ),
                {"id": change_id},
            ).scalar_one()
        )


def make_tenant(
    engine: Any,
    people: Mapping[str, tuple[tuple[str, ...], str, str]] = DEFAULT,
    *,
    grantable: list[str] = GRANTABLE,
) -> Tenant:
    tenant_id = str(uuid.uuid4())
    t = Tenant(tenant_id, {})
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO tenants (id, name) VALUES (CAST(:t AS uuid), :n)"),
            {"t": tenant_id, "n": f"people-{tenant_id}"},
        )
        for name, (roles, status, kind) in people.items():
            user_id = str(uuid.uuid4())
            conn.execute(
                text(
                    "INSERT INTO users (id, tenant_id, email, kind, status) VALUES "
                    "(CAST(:u AS uuid), CAST(:t AS uuid), :e, :k, :s)"
                ),
                {
                    "u": user_id,
                    "t": tenant_id,
                    "e": None if kind == "service" else t.email(name),
                    "k": kind,
                    "s": status,
                },
            )
            commands.set_roles(conn, tenant_id, user_id, roles, ())
            t.ids[name] = user_id
    PostgresPeopleChanges(engine).set_grantable_roles(tenant_id, grantable)
    return t


def revision(engine: Any, user_id: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT auth_revision FROM users WHERE id = CAST(:u AS uuid)"), {"u": user_id}
            ).scalar_one()
        )


def record(
    engine: Any,
    t: Tenant,
    kind: str,
    subject: str,
    *,
    add: tuple[str, ...] = (),
    remove: tuple[str, ...] = (),
    proposer: str = "adm",
) -> str:
    """Records a change as the API would, but without the Python checks, so the database
    function meets it on its own."""
    change_id = str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO people_changes (id, tenant_id, subject, kind, roles_added, "
                "roles_removed, base_revision, proposed_by, source, run_id) VALUES "
                "(CAST(:id AS uuid), CAST(:t AS uuid), CAST(:s AS uuid), :k, "
                "CAST(:add AS text[]), CAST(:rm AS text[]), "
                "(SELECT auth_revision FROM users WHERE id = CAST(:s AS uuid)), "
                "CAST(:p AS uuid), 'api', CAST(:run AS uuid))"
            ),
            {
                "id": change_id,
                "t": t.id,
                "s": t[subject],
                "k": kind,
                "add": sorted(add),
                "rm": sorted(remove),
                "p": t[proposer],
                "run": run_id_for(change_id) if needs_approval(kind, add) else None,
            },
        )
    return change_id


def approve(engine: Any, change: PeopleChange | str, decider: str) -> None:
    """The run, its step `apply` naming the change, and a decided approval (what S3's run will
    write), so the function's guards are reached."""
    with engine.begin() as conn:
        row = (
            conn.execute(
                text(
                    "SELECT CAST(id AS text) AS id, CAST(tenant_id AS text) AS tenant_id, "
                    "CAST(run_id AS text) AS run_id, CAST(proposed_by AS text) AS proposed_by "
                    "FROM people_changes WHERE id = CAST(:id AS uuid)"
                ),
                {"id": change if isinstance(change, str) else change.id},
            )
            .mappings()
            .one()
        )
        plan_id, step_id, approval_id = (str(uuid.uuid4()) for _ in range(3))
        conn.execute(
            text(
                "INSERT INTO runs (id, tenant_id, acting_user_id, objective, profile, "
                "current_plan_version) VALUES (CAST(:r AS uuid), CAST(:t AS uuid), "
                "CAST(:p AS uuid), 'people change', 'people', 1)"
            ),
            {"r": row["run_id"], "t": row["tenant_id"], "p": row["proposed_by"]},
        )
        conn.execute(
            text(
                "INSERT INTO plans (id, run_id, version, steps, planner_model) "
                "VALUES (CAST(:id AS uuid), CAST(:r AS uuid), 1, '[]', 'server')"
            ),
            {"id": plan_id, "r": row["run_id"]},
        )
        conn.execute(
            text(
                "INSERT INTO steps (id, run_id, plan_id, step_key, tool_name, tool_version, "
                "args_template, resolved_args, action_hash) VALUES (CAST(:id AS uuid), "
                "CAST(:r AS uuid), CAST(:p AS uuid), 'apply', 'gawe.people.apply', '1.0.0', '{}', "
                "CAST(:args AS jsonb), :h)"
            ),
            {
                "id": step_id,
                "r": row["run_id"],
                "p": plan_id,
                "args": json.dumps({"change_id": row["id"]}),
                "h": HASH,
            },
        )
        conn.execute(
            text(
                "INSERT INTO approvals (id, step_id, action_hash, approver_role, requested_by, "
                "expires_at) VALUES (CAST(:id AS uuid), CAST(:s AS uuid), :h, 'security_admin', "
                "CAST(:p AS uuid), now() + interval '1 hour')"
            ),
            {"id": approval_id, "s": step_id, "h": HASH, "p": row["proposed_by"]},
        )
        conn.execute(
            text(
                "UPDATE approvals SET decided_by = CAST(:d AS uuid), decision = 'approved', "
                "decided_at = now() WHERE id = CAST(:id AS uuid)"
            ),
            {"d": decider, "id": approval_id},
        )


def refused(code: str, fn: Callable[[], Any]) -> None:
    with pytest.raises(PeopleChangeRefused) as caught:
        fn()
    assert caught.value.code == code, caught.value.detail


# -- recording -------------------------------------------------------------------------------


def test_a_proposal_records_its_base_and_derived_run(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    t = make_tenant(engine)
    before = revision(engine, t["tgt"])
    change, proposal = store.propose(
        t.id, t["adm"], ChangeRequest("roles", t["tgt"], add=("legal_reviewer", "admin"))
    )
    assert change.state == "proposed" and change.source == "api" and change.needs_approval
    assert change.base_revision == before and change.subject == t["tgt"]
    assert change.roles_added == ("admin", "legal_reviewer") == proposal.add
    assert change.run_id == run_id_for(change.id) and change.proposed_by == t["adm"]
    assert store.get(t.id, change.id) == change


def test_a_removal_has_no_run_and_a_new_invite_no_base(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    t = make_tenant(engine)
    removal, _ = store.propose(
        t.id, t["adm"], ChangeRequest("roles", t["tgt"], remove=("case_manager",))
    )
    assert removal.run_id is None and not removal.needs_approval
    invite, _ = store.propose(t.id, t["adm"], ChangeRequest("invite", email=t.email("new")))
    assert invite.subject is None and invite.base_revision is None and invite.run_id is not None


def test_a_second_open_invite_for_one_email_is_refused(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    t = make_tenant(engine)
    first, _ = store.propose(t.id, t["adm"], ChangeRequest("invite", email=t.email("new")))
    refused(
        "invite_pending",
        lambda: store.propose(
            t.id, t["adm"], ChangeRequest("invite", email=t.email("new").upper())
        ),
    )
    assert store.settle(first.id, "cancelled", "orphan_no_run")
    assert store.propose(t.id, t["adm"], ChangeRequest("invite", email=t.email("new")))


def test_a_refused_proposal_records_nothing(engine: Any, store: PostgresPeopleChanges) -> None:
    t = make_tenant(engine)
    refused(
        "no_change",
        lambda: store.propose(
            t.id, t["adm"], ChangeRequest("roles", t["tgt"], add=("case_manager",))
        ),
    )
    assert store.list(t.id) == []


def test_settling_happens_once_and_never_to_applied(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    t = make_tenant(engine)
    change, _ = store.propose(
        t.id, t["adm"], ChangeRequest("roles", t["tgt"], add=("legal_reviewer",))
    )
    assert store.settle(change.id, "superseded", "person_changed")
    assert not store.settle(change.id, "rejected")
    with pytest.raises(ValueError):
        store.settle(change.id, "applied")
    settled = store.get(t.id, change.id)
    assert settled is not None and settled.state == "superseded"
    assert settled.code == "person_changed" and settled.settled_at is not None


def test_listing_by_subject_and_state_within_the_tenant(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    t, other = make_tenant(engine), make_tenant(engine)
    a, _ = store.propose(t.id, t["adm"], ChangeRequest("roles", t["tgt"], add=("legal_reviewer",)))
    b, _ = store.propose(t.id, t["adm"], ChangeRequest("roles", t["sec2"], add=("legal_reviewer",)))
    store.settle(b.id, "rejected")
    assert {c.id for c in store.list(t.id)} == {a.id, b.id}
    assert [c.id for c in store.list(t.id, subject=t["tgt"])] == [a.id]
    assert [c.id for c in store.list(t.id, state="rejected")] == [b.id]
    assert store.list(other.id) == [] and store.get(other.id, a.id) is None
    assert store.get(t.id, "not-a-uuid") is None and store.list(t.id, subject="x") == []


def test_members_show_status_roles_link_and_revision(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    t = make_tenant(engine)
    by_id = {m.user_id: m for m in store.members(t.id)}
    assert by_id[t["adm"]].roles == {"admin"} and by_id[t["adm"]].status == "active"
    assert by_id[t["svc"]].kind == "service" and by_id[t["svc"]].email is None
    assert not by_id[t["tgt"]].linked and by_id[t["tgt"]].revision == revision(engine, t["tgt"])
    assert store.grantable_roles(t.id) == set(GRANTABLE)


# -- applying ----------------------------------------------------------------------------------


def test_an_immediate_removal_applies_and_returns_the_new_revision(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    t = make_tenant(engine)
    change, _ = store.propose(
        t.id, t["adm"], ChangeRequest("roles", t["tgt"], remove=("case_manager",))
    )
    before = revision(engine, t["tgt"])
    assert apply(engine, store, change.id) == before + 1
    applied = store.get(t.id, change.id)
    assert applied is not None and applied.state == "applied" and applied.approval_id is None
    refused("already_applied", lambda: apply(engine, store, change.id))


def test_an_approved_grant_applies(engine: Any, store: PostgresPeopleChanges) -> None:
    t = make_tenant(engine)
    change, _ = store.propose(
        t.id, t["adm"], ChangeRequest("roles", t["tgt"], add=("legal_reviewer",))
    )
    refused("approval_missing", lambda: apply(engine, store, change.id))
    approve(engine, change, t["sec"])
    apply(engine, store, change.id)
    with engine.connect() as conn:
        assert {m.user_id: m for m in members(conn, t.id)}[t["tgt"]].roles == {
            "case_manager",
            "legal_reviewer",
        }


# Each case: tenant people, the change (kind, subject, add, remove, proposer), who approves (if
# it needs approval), and the code both the Python checks and the database function give.
AGREEMENT: list[tuple[str, Mapping[str, Any], tuple[Any, ...], str | None, str]] = [
    ("unknown role", DEFAULT, ("roles", "tgt", ("made_up",), (), "adm"), "sec", "unknown_role"),
    ("a service", DEFAULT, ("disable", "svc", (), (), "adm"), None, "not_a_person"),
    (
        "the last other security_admin",
        {k: v for k, v in DEFAULT.items() if k != "sec2"},
        ("roles", "sec", (), ("security_admin",), "adm"),
        None,
        "no_governing_pair",
    ),
    (
        "the only admin",
        DEFAULT,
        ("disable", "adm", (), (), "sec"),
        None,
        "no_governing_pair",
    ),
    (
        "one person holding both roles",
        {"both": (("admin", "security_admin"), "active", "person"), "tgt": DEFAULT["tgt"]},
        ("disable", "tgt", (), (), "both"),
        None,
        "no_governing_pair",
    ),
    ("a role not held", DEFAULT, ("roles", "tgt", (), ("admin",), "adm"), None, "no_change"),
    (
        "someone disabled",
        {**DEFAULT, "gone": ((), "disabled", "person")},
        ("disable", "gone", (), (), "adm"),
        None,
        "no_change",
    ),
    ("someone active", DEFAULT, ("enable", "tgt", (), (), "adm"), "sec", "no_change"),
    (
        "a role held",
        DEFAULT,
        ("roles", "tgt", ("case_manager",), (), "adm"),
        "sec",
        "no_change",
    ),
]


@pytest.mark.parametrize(
    ("people", "change", "decider", "code"),
    [case[1:] for case in AGREEMENT],
    ids=[case[0] for case in AGREEMENT],
)
def test_the_python_checks_and_the_function_agree(
    engine: Any,
    store: PostgresPeopleChanges,
    people: Mapping[str, Any],
    change: tuple[Any, ...],
    decider: str | None,
    code: str,
) -> None:
    kind, subject, add, remove, proposer = change
    t = make_tenant(engine, people)
    with engine.connect() as conn:
        now = members(conn, t.id)
    refused(
        code,
        lambda: propose(
            ChangeRequest(kind, t[subject], add=add, remove=remove),
            proposer=t[proposer],
            members=now,
            grantable=GRANTABLE,
        ),
    )
    change_id = record(engine, t, kind, subject, add=add, remove=remove, proposer=proposer)
    if decider is not None:
        approve(engine, change_id, t[decider])
    refused(code, lambda: apply(engine, store, change_id))
    left = store.get(t.id, change_id)
    assert left is not None and left.state == "proposed"


# -- the tenant lock (D4) -----------------------------------------------------------------------


def wait_for_lock_wait(engine: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            if conn.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted")).scalar_one():
                return
        time.sleep(0.02)
    raise AssertionError("the second change never waited on the lock")


def holding(engine: Any, statement: str, params: Mapping[str, Any], then: Callable[[], Any]) -> Any:
    """Runs `statement` in a transaction left open, starts `then` in a thread, waits until it
    is blocked on a lock, commits, and returns what `then` returned or raised."""
    result: dict[str, Any] = {}

    def worker() -> None:
        try:
            result["value"] = then()
        except Exception as exc:  # noqa: BLE001 - handed back to the test
            result["error"] = exc

    conn = engine.connect()
    try:
        tx = conn.begin()
        conn.execute(text(statement), params)
        thread = threading.Thread(target=worker)
        thread.start()
        wait_for_lock_wait(engine)
        tx.commit()
        thread.join(10)
        assert not thread.is_alive()
    finally:
        conn.close()
    return result


def test_two_admins_disabling_two_security_admins_at_once(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    people = {**DEFAULT, "adm2": (("admin",), "active", "person")}
    t = make_tenant(engine, people)
    first, _ = store.propose(t.id, t["adm"], ChangeRequest("disable", t["sec"]))
    second, _ = store.propose(t.id, t["adm2"], ChangeRequest("disable", t["sec2"]))
    result = holding(
        engine,
        "SELECT apply_people_change(CAST(:id AS uuid))",
        {"id": first.id},
        lambda: apply(engine, store, second.id),
    )
    error = result.get("error")
    assert isinstance(error, PeopleChangeRefused) and error.code == "no_governing_pair"
    states = {c.id: c.state for c in store.list(t.id)}
    assert states == {first.id: "applied", second.id: "proposed"}


def test_an_operator_disable_waits_for_an_api_removal(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    t = make_tenant(engine)
    removal, _ = store.propose(
        t.id, t["adm"], ChangeRequest("roles", t["sec2"], remove=("security_admin",))
    )
    result = holding(
        engine,
        "SELECT apply_people_change(CAST(:id AS uuid))",
        {"id": removal.id},
        lambda: commands.disable(engine, t.id, t.email("sec")),
    )
    error = result.get("error")
    assert isinstance(error, commands.AdminError) and "governing pair" in str(error)
    with engine.connect() as conn:
        assert {m.user_id: m for m in members(conn, t.id)}[t["sec"]].status == "active"


def test_a_first_sign_in_racing_a_pending_change_supersedes_it(
    engine: Any, store: PostgresPeopleChanges
) -> None:
    t = make_tenant(engine, {**DEFAULT, "inv": ((), "invited", "person")})
    change, _ = store.propose(
        t.id, t["adm"], ChangeRequest("roles", t["inv"], add=("legal_reviewer",))
    )
    approve(engine, change, t["sec"])
    # The sign-in holds the person's row (as linking does) and needs no tenant lock, so the
    # apply waits on the person and there is no deadlock.
    result = holding(
        engine,
        "UPDATE users SET status = 'active' WHERE id = CAST(:u AS uuid)",
        {"u": t["inv"]},
        lambda: apply(engine, store, change.id),
    )
    error = result.get("error")
    assert isinstance(error, PeopleChangeRefused) and error.code == "person_changed"


# -- operator commands (D4, D7) -----------------------------------------------------------------


def operator_rows(engine: Any, tenant_id: str) -> list[dict[str, Any]]:
    with engine.connect() as conn:
        return [
            dict(r)
            for r in conn.execute(
                text(
                    "SELECT kind, CAST(subject AS text) AS subject, email, display_name, "
                    "roles_added, roles_removed, base_revision, state, run_id, proposed_by "
                    "FROM people_changes WHERE tenant_id = CAST(:t AS uuid) "
                    "AND source = 'operator' ORDER BY created_at, id"
                ),
                {"t": tenant_id},
            ).mappings()
        ]


def test_a_tenants_first_admin_needs_the_flag(engine: Any) -> None:
    t = make_tenant(engine, {})
    with pytest.raises(commands.AdminError, match="--allow-no-governing-pair"):
        commands.invite(engine, t.id, "first@example.test", roles=["admin"])
    assert operator_rows(engine, t.id) == []
    user = commands.invite(
        engine,
        t.id,
        "first@example.test",
        roles=["admin"],
        display_name="First Admin",
        allow_no_governing_pair=True,
    )
    [row] = operator_rows(engine, t.id)
    assert row["kind"] == "invite" and row["subject"] == user and row["state"] == "applied"
    assert row["roles_added"] == ["admin"] and row["display_name"] == "First Admin"
    assert row["base_revision"] is None and row["run_id"] is None and row["proposed_by"] is None


def test_operator_commands_record_their_changes_and_move_revisions(engine: Any) -> None:
    t = make_tenant(engine)
    before = revision(engine, t["tgt"])
    commands.change_roles(
        engine, t.id, t.email("tgt"), add=["legal_reviewer"], remove=["case_manager"]
    )
    commands.disable(engine, t.id, t.email("tgt"))
    commands.disable(engine, t.id, t.email("tgt"))  # already disabled: nothing to record
    commands.enable(engine, t.id, t.email("tgt"))
    commands.change_roles(engine, t.id, t.email("tgt"), add=["legal_reviewer"], remove=[])
    rows = operator_rows(engine, t.id)
    assert [r["kind"] for r in rows] == ["roles", "disable", "enable"]
    assert rows[0]["roles_added"] == ["legal_reviewer"]
    assert rows[0]["roles_removed"] == ["case_manager"]
    assert rows[0]["base_revision"] == before
    assert rows[1]["base_revision"] == before + 2 and rows[2]["base_revision"] == before + 3
    assert revision(engine, t["tgt"]) == before + 4
    assert all(r["state"] == "applied" and r["run_id"] is None for r in rows)


def test_operator_commands_refuse_to_break_the_pair_without_the_flag(engine: Any) -> None:
    t = make_tenant(engine, {k: v for k, v in DEFAULT.items() if k != "sec2"})
    before = revision(engine, t["sec"])
    for attempt in (
        lambda: commands.disable(engine, t.id, t.email("sec")),
        lambda: commands.change_roles(engine, t.id, t.email("adm"), add=[], remove=["admin"]),
        lambda: commands.disable_user(engine, t.id, t["adm"]),
    ):
        with pytest.raises(commands.AdminError, match="governing pair"):
            attempt()
    assert revision(engine, t["sec"]) == before and operator_rows(engine, t.id) == []
    commands.disable(engine, t.id, t.email("sec"), allow_no_governing_pair=True)
    assert [r["kind"] for r in operator_rows(engine, t.id)] == ["disable"]


def test_disabling_a_service_is_not_a_people_change(engine: Any) -> None:
    t = make_tenant(engine)
    commands.disable_user(engine, t.id, t["svc"])
    assert operator_rows(engine, t.id) == []
