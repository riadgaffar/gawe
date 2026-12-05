"""M36 S2: `GET /v1/people` and the names on `GET /v1/me`, over HTTP with the token file's
directory (design D5, D7). The Postgres backend has its own tests in tests/contract."""

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from gawe.api.app import SERVICE_ROUTES, create_app  # noqa: E402
from gawe.api.auth import SERVICE, Identity, TokenAuthenticator, hash_token, new_token  # noqa: E402
from gawe.api.people import MAX_LOOKUP, PeopleDirectory, Person  # noqa: E402
from tests.unit.test_write_readback import Env  # noqa: E402

ANN = Identity("t1", "u-ann", frozenset({"case_manager"}))
BEN = Identity("t1", "u-ben", frozenset({"legal_reviewer"}))
CY = Identity("t2", "u-cy", frozenset({"case_manager"}))  # another tenant
BOT = Identity("t1", "u-bot", frozenset({"case_manager"}), kind=SERVICE)
CALLERS = {"ann": ANN, "ben": BEN, "cy": CY, "bot": BOT}

DIRECTORY = PeopleDirectory(
    {
        ("t1", "u-ann"): Person("u-ann", "person", "Ann Example", "ann@example.test"),
        ("t1", "u-ben"): Person("u-ben", "person", "Ben Example", None),  # no email
        ("t1", "u-gone"): Person("u-gone", "person", "Gone Person", "gone@example.test"),
        ("t1", "u-bot"): Person("u-bot", "service", "Nightly bot", None),
        ("t1", "u-odd"): Person("u-odd", "person", "Odd‮Name", "odd@example.test"),
        ("t2", "u-cy"): Person("u-cy", "person", "Cy Elsewhere", "cy@example.test"),
    }
)


class World:
    def __init__(self, tmp_path: Path, people: Any = DIRECTORY) -> None:
        self.tokens = {name: new_token() for name in CALLERS}
        auth = TokenAuthenticator({hash_token(self.tokens[n]): i for n, i in CALLERS.items()})
        service = Env(tmp_path, "crm").service
        self.http = TestClient(create_app(service=service, authenticator=auth, people=people))

    def get(self, who: str, path: str, **params: Any) -> Any:
        return self.http.get(
            path, params=params, headers={"Authorization": f"Bearer {self.tokens[who]}"}
        )


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_people_in_the_callers_tenant_come_back_in_the_order_asked(world: World) -> None:
    r = world.get("ann", "/v1/people", id=["u-ben", "u-ann", "u-ben"])
    assert r.status_code == 200
    assert r.json() == [
        {"user_id": "u-ben", "kind": "person", "name": "Ben Example", "email": None},
        {"user_id": "u-ann", "kind": "person", "name": "Ann Example", "email": "ann@example.test"},
    ]


def test_another_tenants_id_is_left_out_exactly_like_an_unknown_one(world: World) -> None:
    other = world.get("ann", "/v1/people", id=["u-cy"]).json()
    unknown = world.get("ann", "/v1/people", id=["u-nobody"]).json()
    assert other == unknown == []
    assert world.get("cy", "/v1/people", id=["u-ann", "u-cy"]).json() == [
        {"user_id": "u-cy", "kind": "person", "name": "Cy Elsewhere", "email": "cy@example.test"}
    ]


def test_no_ids_is_an_empty_answer(world: World) -> None:
    assert world.get("ann", "/v1/people").json() == []


def test_at_most_100_ids(world: World) -> None:
    assert (
        world.get("ann", "/v1/people", id=[f"u-{n}" for n in range(MAX_LOOKUP)]).status_code == 200
    )
    r = world.get("ann", "/v1/people", id=[f"u-{n}" for n in range(MAX_LOOKUP + 1)])
    assert r.status_code == 422 and r.json()["error"]["code"] == "bad_request"


def test_a_script_cannot_look_people_up(world: World) -> None:
    assert ("GET", "/v1/people") not in SERVICE_ROUTES
    r = world.get("bot", "/v1/people", id=["u-ann"])
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"


def test_a_service_comes_back_without_an_email(world: World) -> None:
    assert world.get("ann", "/v1/people", id=["u-bot"]).json() == [
        {"user_id": "u-bot", "kind": "service", "name": "Nightly bot", "email": None}
    ]


def test_a_name_that_breaks_the_rule_comes_back_as_null(world: World) -> None:
    assert world.get("ann", "/v1/people", id=["u-odd"]).json() == [
        {"user_id": "u-odd", "kind": "person", "name": None, "email": "odd@example.test"}
    ]


def test_me_carries_the_name_and_email_when_known(world: World) -> None:
    me = world.get("ann", "/v1/me").json()
    assert (me["name"], me["email"]) == ("Ann Example", "ann@example.test")
    assert world.get("bot", "/v1/me").json()["name"] == "Nightly bot"


def test_without_a_directory_nobody_is_known(tmp_path: Path) -> None:
    world = World(tmp_path, people=None)
    assert world.get("ann", "/v1/people", id=["u-ann"]).json() == []
    me = world.get("ann", "/v1/me").json()
    assert (me["user_id"], me["name"], me["email"]) == ("u-ann", None, None)
