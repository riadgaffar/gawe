"""M33 S4 in token mode (D9): every people route gives one fixed answer, whoever asks, and no
profile list offers `people`. The routes with people on are tested on Postgres
(`tests/contract/test_people_api.py`)."""

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from gawe.api.app import create_app  # noqa: E402
from gawe.api.auth import Identity, TokenAuthenticator, hash_token, new_token  # noqa: E402
from gawe.api.background import InlineBackground  # noqa: E402
from gawe.api.wiring import assemble, memory_stores  # noqa: E402
from gawe.apps import contract_review as cr  # noqa: E402
from gawe.llm.fake import FakeProvider  # noqa: E402
from tests.helpers import signer  # noqa: E402

PEOPLE = {
    "dana": Identity("t1", "dana", frozenset({"admin"})),
    "sam": Identity("t1", "sam", frozenset({"security_admin"})),
    "alice": Identity("t1", "alice", frozenset({"case_manager"})),
}
TOKENS = {key: new_token() for key in PEOPLE}


@pytest.fixture
def http(tmp_path: Path) -> TestClient:
    service = assemble(
        cr.bundle(tmp_path),
        stores=memory_stores(),
        signer=signer(),
        provider=FakeProvider([]),
        background=InlineBackground(),
    )
    auth = TokenAuthenticator({hash_token(TOKENS[k]): who for k, who in PEOPLE.items()})
    return TestClient(create_app(service=service, authenticator=auth))


def call(http: TestClient, method: str, path: str, who: str, body: Any = None) -> Any:
    return http.request(method, path, headers={"Authorization": f"Bearer {TOKENS[who]}"}, json=body)


ROUTES = [
    ("GET", "/v1/people/members", None),
    ("GET", "/v1/people/changes", None),
    ("GET", "/v1/people/changes/00000000-0000-0000-0000-000000000001", None),
    ("POST", "/v1/people/changes", {"kind": "invite", "email": "x@example.test"}),
]


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
@pytest.mark.parametrize("who", ["dana", "sam", "alice"])
def test_every_people_route_refuses_in_token_mode(
    http: TestClient, method: str, path: str, body: Any, who: str
) -> None:
    answer = call(http, method, path, who, body)
    assert answer.status_code == 404
    assert answer.json()["error"] == {
        "code": "people_need_oidc",
        "message": "people are managed through the API only in OIDC mode",
    }


def test_people_is_never_an_offered_profile(http: TestClient) -> None:
    assert "people" not in call(http, "GET", "/v1/profiles", "alice").json()
    assert "people" not in call(http, "GET", "/v1/profile-inputs", "alice").json()
    started = call(http, "POST", "/v1/runs", "dana", {"objective": "o", "profile": "people"})
    assert started.status_code == 422


def test_a_body_with_unknown_fields_or_kinds_is_refused(http: TestClient) -> None:
    for body in ({"kind": "promote"}, {"kind": "invite", "role": "admin"}):
        assert call(http, "POST", "/v1/people/changes", "dana", body).status_code == 422
