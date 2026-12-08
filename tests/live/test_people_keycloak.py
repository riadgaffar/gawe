"""M33 S6: governed people changes against the local Keycloak test realm (`make test-oidc-live`).

Like the M32 live tests, these run only with `GAWE_OIDC_LIVE=1`, Keycloak up (`make oidc-dev`)
and `GAWE_TEST_DATABASE_URL` set, in a throwaway schema; `make check` never runs them. Unlike
them, the API runs on the Postgres stores, because people changes exist only there.

Alice (`admin`) and Bob (`security_admin`) are the first pair, set up by operator commands with
the flag. Alice invites Carol with `legal_reviewer`; a second invite while the first is open is
refused; Bob approves; Carol signs in for the first time and has the role; Alice removes it at
once, and Carol's next request no longer has it.
"""

import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

LIVE = os.environ.get("GAWE_OIDC_LIVE") == "1" and bool(os.environ.get("GAWE_TEST_DATABASE_URL"))
pytestmark = pytest.mark.skipif(
    not LIVE,
    reason="live OIDC tests: run `make test-oidc-live` with Keycloak up (`make oidc-dev`)",
)
pytest.importorskip("jwt")
pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import tests.live.test_oidc_keycloak as kc  # noqa: E402  (its helpers, not its tests)
from gawe.admin import commands  # noqa: E402
from gawe.api.app import create_app  # noqa: E402
from gawe.api.background import InlineBackground  # noqa: E402
from gawe.api.wiring import assemble, postgres_stores  # noqa: E402
from gawe.apps import contract_review as cr  # noqa: E402
from gawe.auth.authenticator import OidcAuthenticator  # noqa: E402
from gawe.auth.flow import SignInFlow  # noqa: E402
from gawe.auth.providers import connect, parse_providers  # noqa: E402
from gawe.auth.roles import DatabaseRoleResolver  # noqa: E402
from gawe.auth.sessions import SessionPolicy, SessionStore  # noqa: E402
from gawe.db.people_store import PostgresPeople  # noqa: E402
from gawe.llm.fake import FakeProvider  # noqa: E402
from tests.contract.conftest import TENANT, pg_engine  # noqa: E402, F401
from tests.helpers import signer  # noqa: E402


class PeopleApi:
    """The API as `gawe.api.main` wires it in OIDC mode: Postgres stores with people changes."""

    def __init__(self, engine: Any, tmp_path: Path) -> None:
        configs = parse_providers(
            {
                "providers": [
                    {
                        "name": "keycloak",
                        "display_name": "Keycloak",
                        "issuer": kc.ISSUER,
                        "client_id": "gawe-ui",
                        "client_secret_env": "KC_SECRET",
                        "redirect_uri": kc.CALLBACK,
                        "tenant_id": TENANT,
                        "machine_profile": "keycloak",
                        "api_audience": "gawe-api",
                    }
                ]
            },
            {"KC_SECRET": kc.SECRETS["gawe-ui"]},
        )
        providers = connect(configs, httpx.Client())
        sessions = SessionStore(engine, SessionPolicy())
        flow = SignInFlow(engine, providers, sessions, httpx.Client())
        auth = OidcAuthenticator(engine, sessions, providers, DatabaseRoleResolver(engine))
        service = assemble(
            cr.bundle(tmp_path),
            stores=postgres_stores(engine, people=True),
            signer=signer(),
            provider=FakeProvider([]),
            background=InlineBackground(),
        )
        self.http = TestClient(
            create_app(
                service=service, authenticator=auth, sign_in=flow, people=PostgresPeople(engine)
            )
        )

    def sign_in(self, user: str) -> str:
        with kc.Browser(timeout=10) as browser:  # each person their own browser
            started = self.http.post("/v1/auth/oidc/start", json={"provider": "keycloak"}).json()
            callback = kc.sign_in_at_keycloak(browser, started["authorization_url"], user)
        query = {k: v[0] for k, v in parse_qs(urlsplit(callback).query).items()}
        finished = self.http.post(
            "/v1/auth/oidc/finish",
            json={
                "provider": "keycloak",
                "code": query["code"],
                "state": query["state"],
                **({"iss": query["iss"]} if "iss" in query else {}),
            },
        )
        assert finished.status_code == 200, finished.text
        return str(finished.json()["session_token"])

    def as_(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def api(pg_engine: Any, tmp_path_factory: pytest.TempPathFactory) -> PeopleApi:  # noqa: F811
    for user, role in (("alice", "admin"), ("bob", "security_admin")):
        commands.invite(
            pg_engine, TENANT, kc.EMAILS[user], roles=[role], allow_no_governing_pair=True
        )
    return PeopleApi(pg_engine, tmp_path_factory.mktemp("people"))


def test_an_invite_is_approved_signed_in_and_a_removal_counts_at_once(api: PeopleApi) -> None:
    # The pair signs in: they become active, so the company has its governing pair.
    alice, bob = api.sign_in("alice"), api.sign_in("bob")
    members = api.http.get("/v1/people/members", headers=api.as_(alice)).json()
    assert {m["email"]: m["status"] for m in members}[kc.EMAILS["bob"]] == "active"

    invite = {"kind": "invite", "email": kc.EMAILS["carol"], "add": ["legal_reviewer"]}
    proposed = api.http.post("/v1/people/changes", json=invite, headers=api.as_(alice))
    assert proposed.status_code == 201, proposed.text
    change_id = proposed.json()["change"]["change_id"]
    assert proposed.json()["preview"]["reads_every_run"] is True

    again = api.http.post("/v1/people/changes", json=invite, headers=api.as_(alice))
    assert again.status_code == 409 and again.json()["error"]["code"] == "invite_pending"

    # Alice can't approve her own proposal; Bob can.
    assert api.http.get("/v1/approvals", headers=api.as_(alice)).json() == []
    (approval,) = api.http.get("/v1/approvals", headers=api.as_(bob)).json()
    assert approval["preparation"]["people_change"]["email"] == kc.EMAILS["carol"]
    decided = api.http.post(
        f"/v1/approvals/{approval['approval_id']}/decision",
        json={"decision": "approved", "action_hash": approval["action_hash"]},
        headers=api.as_(bob),
    )
    assert decided.status_code == 200, decided.text
    change = api.http.get(f"/v1/people/changes/{change_id}", headers=api.as_(alice)).json()
    assert change["state"] == "applied"

    carol = api.sign_in("carol")
    me = api.http.get("/v1/me", headers=api.as_(carol)).json()
    assert me["roles"] == ["legal_reviewer"]

    removal = api.http.post(
        "/v1/people/changes",
        json={"kind": "roles", "user_id": me["user_id"], "remove": ["legal_reviewer"]},
        headers=api.as_(alice),
    )
    assert removal.status_code == 202, removal.text
    # The same session, the next request: roles are read on every request.
    assert api.http.get("/v1/me", headers=api.as_(carol)).json()["roles"] == []
