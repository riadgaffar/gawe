"""M36 S2: people for display, read from `users` (design D5, D7). Skipped unless
GAWE_TEST_DATABASE_URL is set (see conftest); each test writes its own users in the module's
throwaway schema."""

import uuid
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")

from sqlalchemy import text  # noqa: E402

from gawe.admin import commands  # noqa: E402
from gawe.api.people import Person  # noqa: E402
from gawe.db.people_store import PostgresPeople  # noqa: E402
from tests.contract.conftest import TENANT  # noqa: E402

OTHER_TENANT = "00000000-0000-0000-0000-0000000000c9"


@pytest.fixture
def engine(pg_engine: Any) -> Any:
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO tenants (id, name) VALUES (CAST(:t AS uuid), 'people-other') "
                "ON CONFLICT DO NOTHING"
            ),
            {"t": OTHER_TENANT},
        )
    return pg_engine


def person(engine: Any, name: str | None, tenant: str = TENANT, **kw: Any) -> str:
    email = f"p-{uuid.uuid4().hex[:10]}@example.test"
    return commands.invite(
        engine, tenant, email, display_name=name, **kw, allow_no_governing_pair=True
    )


def email_of(engine: Any, user_id: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT email FROM users WHERE id = CAST(:u AS uuid)"), {"u": user_id}
            ).scalar_one()
        )


def test_people_in_the_tenant_come_back_once_in_the_order_asked(engine: Any) -> None:
    ann, ben = person(engine, "Ann Example"), person(engine, None)
    found = PostgresPeople(engine).lookup(TENANT, [ben, ann, ben, ann.upper()])
    assert found == [
        Person(ben, "person", None, email_of(engine, ben)),
        Person(ann, "person", "Ann Example", email_of(engine, ann)),
    ]


def test_another_tenants_user_is_left_out_like_an_unknown_one(engine: Any) -> None:
    elsewhere = person(engine, "Cy Elsewhere", tenant=OTHER_TENANT)
    people = PostgresPeople(engine)
    assert people.lookup(TENANT, [elsewhere]) == people.lookup(TENANT, [str(uuid.uuid4())]) == []
    assert [p.name for p in people.lookup(OTHER_TENANT, [elsewhere])] == ["Cy Elsewhere"]


@pytest.mark.parametrize("bad", ["not-a-uuid", "", "1; DROP TABLE users"])
def test_a_malformed_id_names_nobody(engine: Any, bad: str) -> None:
    ann = person(engine, "Ann Example")
    assert [p.user_id for p in PostgresPeople(engine).lookup(TENANT, [bad, ann])] == [ann]
    assert PostgresPeople(engine).lookup("not-a-tenant", [ann]) == []


def test_a_service_has_no_email(engine: Any) -> None:
    bot = commands.add_service(
        engine,
        TENANT,
        issuer="https://idp.example.test",
        subject=f"svc-{uuid.uuid4().hex[:8]}",
        client_id="c",
        display_name="Nightly bot",
    )
    assert PostgresPeople(engine).lookup(TENANT, [bot]) == [
        Person(bot, "service", "Nightly bot", None)
    ]


def test_a_disabled_person_is_still_returned(engine: Any) -> None:
    email = f"p-{uuid.uuid4().hex[:10]}@example.test"
    gone = commands.invite(
        engine, TENANT, email, display_name="Gone Person", allow_no_governing_pair=True
    )
    commands.disable(engine, TENANT, email, allow_no_governing_pair=True)
    assert [p.name for p in PostgresPeople(engine).lookup(TENANT, [gone])] == ["Gone Person"]


def test_a_stored_name_that_breaks_the_rule_comes_back_as_none(engine: Any) -> None:
    # Written as the owner, past the application: the check can't see format characters.
    odd = person(engine, None)
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE users SET display_name = :n WHERE id = CAST(:u AS uuid)"),
            {"n": "Bob‮Legal", "u": odd},
        )
    (found,) = PostgresPeople(engine).lookup(TENANT, [odd])
    assert found.name is None and found.email == email_of(engine, odd)
