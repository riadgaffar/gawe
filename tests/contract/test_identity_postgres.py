"""M32 S3: sessions, database roles, invite linking, services and operator commands, against a
real Postgres, including the races in design D5.

Skipped unless GAWE_TEST_DATABASE_URL is set (see conftest). Every call commits on its own, as
in production; each test uses its own emails and subjects in the module's schema.
"""

import io
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")

from sqlalchemy import text  # noqa: E402

from gawe.admin import commands  # noqa: E402
from gawe.admin.__main__ import run as admin_run  # noqa: E402
from gawe.auth.linking import (  # noqa: E402
    SignInRefused,
    find_service,
    service_is_active,
    sign_in_person,
)
from gawe.auth.roles import DatabaseRoleResolver  # noqa: E402
from gawe.auth.sessions import SessionPolicy, SessionStore  # noqa: E402
from tests.contract.conftest import TENANT  # noqa: E402
from tests.contract.test_postgres_concurrency import race  # noqa: E402

ISSUER = "https://idp.example.test/realms/acme"
OTHER_TENANT = "00000000-0000-0000-0000-0000000000b9"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def engine(pg_engine: Any) -> Any:
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO tenants (id, name) VALUES (CAST(:t AS uuid), 'identity-other') "
                "ON CONFLICT DO NOTHING"
            ),
            {"t": OTHER_TENANT},
        )
    return pg_engine


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def sessions(engine: Any, clock: Clock) -> SessionStore:
    return SessionStore(engine, SessionPolicy(), clock)


def unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def invited(engine: Any, tenant: str = TENANT, roles: tuple[str, ...] = ()) -> tuple[str, str]:
    email = f"{unique('p')}@example.test"
    return email, commands.invite(engine, tenant, email, roles=roles, allow_no_governing_pair=True)


def sign_in(engine: Any, sessions: SessionStore, email: str | None, subject: str, **kw: Any) -> Any:
    values: dict[str, Any] = {
        "tenant_id": TENANT,
        "issuer": ISSUER,
        "subject": subject,
        "email": email,
        "email_verified": True,
    }
    values.update(kw)
    return sign_in_person(engine, sessions, **values)


def refused(code: str, fn: Any, *args: Any, **kw: Any) -> None:
    with pytest.raises(SignInRefused) as info:
        fn(*args, **kw)
    assert info.value.code == code


def status(engine: Any, user_id: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT status FROM users WHERE id = CAST(:u AS uuid)"), {"u": user_id}
            ).scalar_one()
        )


def identities(engine: Any, user_id: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT count(*) FROM user_identities WHERE user_id = CAST(:u AS uuid)"),
                {"u": user_id},
            ).scalar_one()
        )


# -- sessions ---------------------------------------------------------------------------------


def test_a_session_works_until_its_absolute_expiry(
    engine: Any, sessions: SessionStore, clock: Clock
) -> None:
    email, user = invited(engine)
    signed = sign_in(engine, sessions, email, unique("s"))
    assert sessions.check(signed.session_token).user_id == user  # type: ignore[union-attr]
    for _ in range(5):
        clock.advance(minutes=11)
        assert sessions.check(signed.session_token) is not None
    clock.advance(minutes=6)  # 61 minutes after sign-in
    assert sessions.check(signed.session_token) is None


def test_idle_expiry_and_what_counts_as_use(
    engine: Any, sessions: SessionStore, clock: Clock
) -> None:
    email, _ = invited(engine)
    token = sign_in(engine, sessions, email, unique("s")).session_token
    clock.advance(minutes=20)
    assert sessions.check(token, touch=False) is not None  # a stream's recheck: not use
    clock.advance(minutes=11)
    assert sessions.check(token) is None  # 31 idle minutes


def test_a_request_keeps_the_session_alive(
    engine: Any, sessions: SessionStore, clock: Clock
) -> None:
    email, _ = invited(engine)
    token = sign_in(engine, sessions, email, unique("s")).session_token
    clock.advance(minutes=20)
    assert sessions.check(token) is not None  # use, recorded
    clock.advance(minutes=20)
    assert sessions.check(token) is not None


def test_use_is_recorded_at_most_once_a_minute(
    engine: Any, sessions: SessionStore, clock: Clock
) -> None:
    email, _ = invited(engine)
    token = sign_in(engine, sessions, email, unique("s")).session_token
    clock.advance(seconds=30)
    sessions.check(token)  # under a minute: not written
    clock.advance(minutes=29, seconds=31)  # 30:01 after sign-in, 29:31 after that request
    assert sessions.check(token) is None  # ended up to a minute early, never late


def test_sign_out_ends_the_session(engine: Any, sessions: SessionStore) -> None:
    email, _ = invited(engine)
    token = sign_in(engine, sessions, email, unique("s")).session_token
    assert sessions.revoke(token) is True
    assert sessions.check(token) is None
    assert sessions.revoke(token) is False


def test_a_disabled_person_is_refused_even_before_revocation(
    engine: Any, sessions: SessionStore
) -> None:
    email, user = invited(engine)
    token = sign_in(engine, sessions, email, unique("s")).session_token
    with engine.begin() as conn:  # status only, sessions left open
        conn.execute(
            text("UPDATE users SET status = 'disabled' WHERE id = CAST(:u AS uuid)"), {"u": user}
        )
    assert sessions.check(token) is None


def test_malformed_tokens_are_refused_without_a_lookup(sessions: SessionStore) -> None:
    for value in (None, "", "gs_short", "eyJ.a.b", "gs_" + "a" * 43 + "\n"):
        assert sessions.check(value) is None


# -- roles ------------------------------------------------------------------------------------


def test_roles_come_from_the_database(engine: Any, sessions: SessionStore) -> None:
    email, user = invited(engine, roles=("legal_reviewer", "case_manager"))
    resolver = DatabaseRoleResolver(engine)
    assert resolver.roles(TENANT, user) == {"legal_reviewer", "case_manager"}
    commands.change_roles(
        engine, TENANT, email, add=["admin"], remove=["case_manager"], allow_no_governing_pair=True
    )
    assert resolver.roles(TENANT, user) == {"legal_reviewer", "admin"}
    assert resolver.roles(OTHER_TENANT, user) == frozenset()


# -- linking ----------------------------------------------------------------------------------


def test_first_sign_in_links_an_invite_ignoring_case(engine: Any, sessions: SessionStore) -> None:
    email, user = invited(engine)
    signed = sign_in(engine, sessions, email.upper(), unique("s"))
    assert (signed.user_id, signed.linked_now) == (user, True)
    assert status(engine, user) == "active" and identities(engine, user) == 1


def test_later_sign_ins_match_on_the_subject_not_the_email(
    engine: Any, sessions: SessionStore
) -> None:
    email, user = invited(engine)
    subject = unique("s")
    sign_in(engine, sessions, email, subject)
    again = sign_in(engine, sessions, "changed@example.test", subject, email_verified=False)
    assert (again.user_id, again.linked_now) == (user, False)


def test_unverified_or_missing_email_is_refused(engine: Any, sessions: SessionStore) -> None:
    email, user = invited(engine)
    refused("email_unverified", sign_in, engine, sessions, email, unique("s"), email_verified=False)
    refused("email_unverified", sign_in, engine, sessions, None, unique("s"))
    assert status(engine, user) == "invited"


def test_nobody_invited_is_refused(engine: Any, sessions: SessionStore) -> None:
    refused("not_invited", sign_in, engine, sessions, "stranger@example.test", unique("s"))


def test_an_email_invited_in_another_tenant_is_refused(engine: Any, sessions: SessionStore) -> None:
    email, _ = invited(engine, tenant=OTHER_TENANT)
    refused("not_invited", sign_in, engine, sessions, email, unique("s"))


def test_a_disabled_invite_is_refused(engine: Any, sessions: SessionStore) -> None:
    email, user = invited(engine)
    commands.disable(engine, TENANT, email, allow_no_governing_pair=True)
    refused("not_invited", sign_in, engine, sessions, email, unique("s"))
    assert identities(engine, user) == 0


def test_a_second_subject_for_a_linked_person_is_refused(
    engine: Any, sessions: SessionStore
) -> None:
    email, _ = invited(engine)
    sign_in(engine, sessions, email, unique("s"))
    refused("not_invited", sign_in, engine, sessions, email, unique("s"))


def test_an_active_person_without_a_link_is_not_linked_by_email(
    engine: Any, sessions: SessionStore
) -> None:
    refused("not_invited", sign_in, engine, sessions, "alice@t.test", unique("s"))


def test_a_link_in_another_tenant_is_refused(engine: Any, sessions: SessionStore) -> None:
    email, _ = invited(engine, tenant=OTHER_TENANT)
    subject = unique("s")
    sign_in(engine, sessions, email, subject, tenant_id=OTHER_TENANT)
    refused("not_a_person", sign_in, engine, sessions, email, subject)


def test_a_service_identity_cannot_sign_in_as_a_person(engine: Any, sessions: SessionStore) -> None:
    subject = unique("svc")
    commands.add_service(
        engine, TENANT, issuer=ISSUER, subject=subject, client_id="c", display_name="bot"
    )
    refused("not_a_person", sign_in, engine, sessions, "bot@example.test", subject)


def test_linking_by_subject_needs_no_email(engine: Any, sessions: SessionStore) -> None:
    email, user = invited(engine)
    subject = unique("s")
    commands.link(engine, TENANT, email, issuer=ISSUER, subject=subject)
    signed = sign_in(engine, sessions, None, subject, email_verified=False)
    assert (signed.user_id, signed.linked_now) == (user, False)


# -- services ---------------------------------------------------------------------------------


def test_services_are_found_by_subject_and_client(engine: Any) -> None:
    subject = unique("svc")
    user = commands.add_service(
        engine, TENANT, issuer=ISSUER, subject=subject, client_id="script-1", display_name="s1"
    )
    found = find_service(engine, issuer=ISSUER, subject=subject, client_id="script-1")
    assert (found.tenant_id, found.user_id) == (TENANT, user)
    refused("client", find_service, engine, issuer=ISSUER, subject=subject, client_id="script-2")
    refused("not_a_service", find_service, engine, issuer=ISSUER, subject="nobody", client_id="x")
    assert service_is_active(engine, TENANT, user)
    commands.disable_user(engine, TENANT, user, allow_no_governing_pair=True)
    refused(
        "not_active", find_service, engine, issuer=ISSUER, subject=subject, client_id="script-1"
    )
    assert not service_is_active(engine, TENANT, user)


def test_a_person_subject_is_not_a_service(engine: Any, sessions: SessionStore) -> None:
    email, _ = invited(engine)
    subject = unique("s")
    sign_in(engine, sessions, email, subject)
    refused("not_a_service", find_service, engine, issuer=ISSUER, subject=subject, client_id="x")


def test_two_services_without_email_in_one_tenant(engine: Any) -> None:
    for n in range(2):
        commands.add_service(
            engine,
            TENANT,
            issuer=ISSUER,
            subject=unique("svc"),
            client_id=f"c{n}",
            display_name=f"s{n}",
        )


# -- operator commands ------------------------------------------------------------------------


def test_disable_revokes_sessions_and_enable_restores(engine: Any, sessions: SessionStore) -> None:
    email, user = invited(engine)
    token = sign_in(engine, sessions, email, unique("s")).session_token
    assert commands.disable(engine, TENANT, email, allow_no_governing_pair=True) == 1
    assert sessions.check(token) is None
    assert commands.enable(engine, TENANT, email, allow_no_governing_pair=True) == "active"
    assert sessions.check(token) is None  # revoked sessions stay revoked


def test_enable_an_unlinked_person_invites_them_again(engine: Any) -> None:
    email, user = invited(engine)
    commands.disable(engine, TENANT, email, allow_no_governing_pair=True)
    assert commands.enable(engine, TENANT, email, allow_no_governing_pair=True) == "invited"


def test_invite_refuses_a_linked_person(engine: Any, sessions: SessionStore) -> None:
    email, _ = invited(engine)
    sign_in(engine, sessions, email, unique("s"))
    with pytest.raises(commands.AdminError, match="already linked"):
        commands.invite(engine, TENANT, email, allow_no_governing_pair=True)


def test_roles_refuse_bad_names(engine: Any) -> None:
    email, _ = invited(engine)
    with pytest.raises(commands.AdminError):
        commands.change_roles(
            engine, TENANT, email, add=["Admin; DROP"], remove=[], allow_no_governing_pair=True
        )


def test_prune_deletes_only_old_ended_rows(
    engine: Any, sessions: SessionStore, clock: Clock
) -> None:
    email, _ = invited(engine)
    old = sign_in(engine, sessions, email, unique("s")).session_token
    sessions.revoke(old)
    _, deleted = commands.prune(
        engine, older_than=timedelta(days=30), now=clock.now + timedelta(days=31)
    )
    assert deleted >= 1


def test_the_cli_asks_before_writing(engine: Any) -> None:
    out = io.StringIO()
    email = f"{unique('cli')}@example.test"
    code = admin_run(
        ["invite", "--tenant", "store-tests", "--email", email],
        engine=engine,
        out=out,
        ask=io.StringIO("n\n"),
    )
    assert code == 1 and "nothing changed" in out.getvalue()
    assert "store-tests" in out.getvalue() and "database" in out.getvalue()
    out = io.StringIO()
    code = admin_run(
        ["invite", "--tenant", "store-tests", "--email", email, "--role", "admin", "--yes"],
        engine=engine,
        out=out,
    )
    # M33: this tenant has no governing pair, so the command says how to go ahead.
    assert code == 2 and "--allow-no-governing-pair" in out.getvalue()
    out = io.StringIO()
    code = admin_run(
        [
            "invite",
            "--tenant",
            "store-tests",
            "--email",
            email,
            "--role",
            "admin",
            "--yes",
            "--allow-no-governing-pair",
        ],
        engine=engine,
        out=out,
    )
    assert code == 0 and "invited" in out.getvalue()
    out = io.StringIO()
    assert admin_run(["check"], engine=engine, out=out) == 0
    assert "0 problem(s)" in out.getvalue()


# -- concurrency (design D5) ------------------------------------------------------------------


def wait_for_lock_wait(engine: Any, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            if conn.execute(text("SELECT count(*) FROM pg_locks WHERE NOT granted")).scalar_one():
                return
        time.sleep(0.02)
    raise AssertionError("the sign-in never waited on the lock")


def test_two_first_sign_ins_by_one_person_both_get_sessions(
    engine: Any, sessions: SessionStore
) -> None:
    for _ in range(5):
        email, user = invited(engine)
        subject = unique("s")
        results = race(2, lambda _n: sign_in(engine, sessions, email, subject))  # noqa: B023 - race() runs it now
        assert all(not isinstance(r, BaseException) for r in results), results
        assert identities(engine, user) == 1
        assert sorted(r.linked_now for r in results) == [False, True]  # one link, one reuse
        assert all(sessions.check(r.session_token) for r in results)


def test_the_loser_of_the_lock_carries_on_through_the_re_read(
    engine: Any, sessions: SessionStore
) -> None:
    # Hold the invite's row lock, start a sign-in that waits on it, then link the person in the
    # holding transaction: the waiting sign-in finds them active and linked by its own subject.
    email, user = invited(engine)
    subject = unique("s")
    holder = engine.connect()
    tx = holder.begin()
    holder.execute(text("SELECT 1 FROM users WHERE id = CAST(:u AS uuid) FOR UPDATE"), {"u": user})
    result: list[Any] = []
    worker = threading.Thread(
        target=lambda: result.append(_attempt(engine, sessions, email, subject))
    )
    worker.start()
    wait_for_lock_wait(engine)
    holder.execute(
        text("UPDATE users SET status = 'active' WHERE id = CAST(:u AS uuid)"), {"u": user}
    )
    holder.execute(
        text(
            "INSERT INTO user_identities (issuer, subject, tenant_id, user_id, kind) "
            "VALUES (:i, :s, CAST(:t AS uuid), CAST(:u AS uuid), 'person')"
        ),
        {"i": ISSUER, "s": subject, "t": TENANT, "u": user},
    )
    tx.commit()
    holder.close()
    worker.join()
    assert not isinstance(result[0], BaseException), result
    assert result[0].user_id == user and result[0].linked_now is False


def test_two_subjects_racing_for_one_invite(engine: Any, sessions: SessionStore) -> None:
    for _ in range(5):
        email, user = invited(engine)
        subjects = [unique("a"), unique("b")]
        results = race(
            2,
            lambda n: _attempt(engine, sessions, email, subjects[n]),  # noqa: B023 - race() runs it now
        )
        wins = [r for r in results if not isinstance(r, BaseException)]
        losses = [r for r in results if isinstance(r, SignInRefused)]
        assert len(wins) == 1 and len(losses) == 1, results
        assert losses[0].code in {"not_invited", "already_linked"}
        assert identities(engine, user) == 1


def _attempt(engine: Any, sessions: SessionStore, email: str, subject: str) -> Any:
    try:
        return sign_in(engine, sessions, email, subject)
    except BaseException as exc:  # noqa: BLE001
        return exc


@pytest.mark.parametrize("linked_first", [False, True], ids=["first-sign-in", "ordinary"])
def test_disable_committing_first_stops_a_waiting_sign_in(
    engine: Any, sessions: SessionStore, linked_first: bool
) -> None:
    email, user = invited(engine)
    subject = unique("s")
    if linked_first:
        sign_in(engine, sessions, email, subject)
    holder = engine.connect()
    tx = holder.begin()
    holder.execute(
        text("UPDATE users SET status = 'disabled' WHERE id = CAST(:u AS uuid)"), {"u": user}
    )
    result: list[Any] = []
    worker = threading.Thread(
        target=lambda: result.append(_attempt(engine, sessions, email, subject))
    )
    worker.start()
    wait_for_lock_wait(engine)
    tx.commit()
    holder.close()
    worker.join()
    assert isinstance(result[0], SignInRefused), result
    assert result[0].code in {"not_invited", "not_active"}


@pytest.mark.parametrize("linked_first", [False, True], ids=["first-sign-in", "ordinary"])
def test_a_sign_in_committing_first_is_revoked_by_disable(
    engine: Any, sessions: SessionStore, linked_first: bool
) -> None:
    email, _ = invited(engine)
    subject = unique("s")
    if linked_first:
        sign_in(engine, sessions, email, subject)
    token = sign_in(engine, sessions, email, subject).session_token
    commands.disable(engine, TENANT, email, allow_no_governing_pair=True)
    assert sessions.check(token) is None


def test_disable_racing_sign_ins_never_leaves_a_working_session(
    engine: Any, sessions: SessionStore
) -> None:
    for _ in range(8):
        email, _ = invited(engine)
        subject = unique("s")
        results = race(
            2,
            lambda n: (
                _attempt(engine, sessions, email, subject)  # noqa: B023 - race() runs it now
                if n == 0
                else commands.disable(engine, TENANT, email, allow_no_governing_pair=True)  # noqa: B023 - race() runs it now
            ),
        )
        signed = results[0]
        if not isinstance(signed, BaseException):
            assert sessions.check(signed.session_token) is None


# -- names (M36) ----------------------------------------------------------------------------


def name_of(engine: Any, user_id: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT display_name FROM users WHERE id = CAST(:u AS uuid)"), {"u": user_id}
        ).scalar_one()


def row_version(engine: Any, user_id: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT xmin::text FROM users WHERE id = CAST(:u AS uuid)"), {"u": user_id}
            ).scalar_one()
        )


def linked(engine: Any, sessions: SessionStore, name: str | None = None) -> tuple[str, str, str]:
    email, user = invited(engine)
    subject = unique("s")
    sign_in(engine, sessions, email, subject, name=name)
    return email, user, subject


def test_a_first_sign_in_stores_the_name(engine: Any, sessions: SessionStore) -> None:
    _, user, _ = linked(engine, sessions, name="Ann Example")
    assert name_of(engine, user) == "Ann Example"


def test_a_later_sign_in_replaces_the_name(engine: Any, sessions: SessionStore) -> None:
    email, user, subject = linked(engine, sessions, name="Ann Example")
    sign_in(engine, sessions, email, subject, name="Ann Married-Name")
    assert name_of(engine, user) == "Ann Married-Name"


def test_the_same_name_writes_nothing(engine: Any, sessions: SessionStore) -> None:
    email, user, subject = linked(engine, sessions, name="Ann Example")
    before = row_version(engine, user)
    sign_in(engine, sessions, email, subject, name="Ann Example")
    assert row_version(engine, user) == before


def test_no_usable_name_keeps_the_operators_name(engine: Any, sessions: SessionStore) -> None:
    # The flow passes None both when the claim is absent and when the rule refused it.
    email = f"{unique('p')}@example.test"
    user = commands.invite(
        engine, TENANT, email, display_name="Ann (from the operator)", allow_no_governing_pair=True
    )
    subject = unique("s")
    sign_in(engine, sessions, email, subject, name=None)
    sign_in(engine, sessions, email, subject)
    assert name_of(engine, user) == "Ann (from the operator)"


def test_a_disabled_persons_refused_sign_in_leaves_the_name(
    engine: Any, sessions: SessionStore
) -> None:
    email, user, subject = linked(engine, sessions, name="Ann Example")
    commands.disable(engine, TENANT, email, allow_no_governing_pair=True)
    refused("not_active", sign_in, engine, sessions, email, subject, name="Someone Else")
    assert name_of(engine, user) == "Ann Example"


def test_a_persons_sign_in_never_touches_a_services_name(
    engine: Any, sessions: SessionStore
) -> None:
    subject = unique("svc")
    service = commands.add_service(
        engine, TENANT, issuer=ISSUER, subject=subject, client_id="c", display_name="Nightly bot"
    )
    refused("not_a_person", sign_in, engine, sessions, "bot@example.test", subject, name="Bob")
    assert name_of(engine, service) == "Nightly bot"


def test_a_sign_in_waits_for_another_holding_the_person_instead_of_deadlocking(
    engine: Any, sessions: SessionStore
) -> None:
    # The holder plays a sign-in that has locked the person as M32 did (FOR SHARE) and is about to
    # write the name. With FOR SHARE in the sign-in too, both would hold the row and then both
    # try to write it: Postgres would end one as a deadlock. With FOR NO KEY UPDATE, the sign-in
    # waits until the holder commits, then writes its own name.
    email, user, subject = linked(engine, sessions, name="Ann Example")
    holder = engine.connect()
    tx = holder.begin()
    holder.execute(text("SELECT 1 FROM users WHERE id = CAST(:u AS uuid) FOR SHARE"), {"u": user})
    result: list[Any] = []
    worker = threading.Thread(
        target=lambda: result.append(_attempt_named(engine, sessions, email, subject, "Ann Second"))
    )
    worker.start()
    wait_for_lock_wait(engine)
    holder.execute(
        text("UPDATE users SET display_name = 'Ann First' WHERE id = CAST(:u AS uuid)"),
        {"u": user},
    )
    tx.commit()
    holder.close()
    worker.join()
    assert not isinstance(result[0], BaseException), result
    assert name_of(engine, user) == "Ann Second"


def test_two_sign_ins_of_one_person_with_new_names_both_succeed(
    engine: Any, sessions: SessionStore
) -> None:
    for _ in range(8):
        email, user, subject = linked(engine, sessions, name="Ann Example")
        names = ["Ann One", "Ann Two"]
        results = race(
            2,
            lambda n: _attempt_named(engine, sessions, email, subject, names[n]),  # noqa: B023 - race() runs it now
        )
        assert all(not isinstance(r, BaseException) for r in results), results
        assert all(sessions.check(r.session_token) for r in results)
        assert name_of(engine, user) in names


def test_disable_committing_first_leaves_the_name_of_a_waiting_sign_in(
    engine: Any, sessions: SessionStore
) -> None:
    email, user, subject = linked(engine, sessions, name="Ann Example")
    holder = engine.connect()
    tx = holder.begin()
    holder.execute(
        text("UPDATE users SET status = 'disabled' WHERE id = CAST(:u AS uuid)"), {"u": user}
    )
    result: list[Any] = []
    worker = threading.Thread(
        target=lambda: result.append(
            _attempt_named(engine, sessions, email, subject, "Someone Else")
        )
    )
    worker.start()
    wait_for_lock_wait(engine)
    tx.commit()
    holder.close()
    worker.join()
    assert isinstance(result[0], SignInRefused) and result[0].code == "not_active", result
    assert name_of(engine, user) == "Ann Example"


def test_a_sign_in_committing_first_keeps_its_name_and_loses_its_session_to_disable(
    engine: Any, sessions: SessionStore
) -> None:
    email, user, subject = linked(engine, sessions, name="Ann Example")
    token = sign_in(engine, sessions, email, subject, name="Ann Renamed").session_token
    commands.disable(engine, TENANT, email, allow_no_governing_pair=True)
    assert sessions.check(token) is None
    assert name_of(engine, user) == "Ann Renamed"


def _attempt_named(engine: Any, sessions: SessionStore, email: str, subject: str, name: str) -> Any:
    try:
        return sign_in(engine, sessions, email, subject, name=name)
    except BaseException as exc:  # noqa: BLE001
        return exc


def test_operator_names_follow_the_rule(engine: Any) -> None:
    email = f"{unique('p')}@example.test"
    user = commands.invite(
        engine, TENANT, email, display_name="  Ann   Example ", allow_no_governing_pair=True
    )
    assert name_of(engine, user) == "Ann Example"
    for bad in ("Ann‮X", "", "a" * 101, "Ann\nExample"):
        with pytest.raises(commands.AdminError, match="that name can't be used"):
            commands.invite(
                engine,
                TENANT,
                f"{unique('p')}@example.test",
                display_name=bad,
                allow_no_governing_pair=True,
            )
        with pytest.raises(commands.AdminError, match="that name can't be used"):
            commands.add_service(
                engine,
                TENANT,
                issuer=ISSUER,
                subject=unique("svc"),
                client_id="c",
                display_name=bad,
            )
