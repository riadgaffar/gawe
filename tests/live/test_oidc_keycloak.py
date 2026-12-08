"""M32 S6: OIDC sign-in against the local Keycloak test realm (`make test-oidc-live`).

These run only with `GAWE_OIDC_LIVE=1`, Keycloak up (`make oidc-dev`, or `docker compose
--profile oidc up -d keycloak`) and `GAWE_TEST_DATABASE_URL` set; `make check` never runs them.
The API runs in this process against the real Keycloak, with the links, sessions and services
in a throwaway Postgres schema (the contract tests' `pg_engine`). The browser is an httpx client
that fills in Keycloak's login form with the realm file's test people.

With `GAWE_OIDC_LIVE_RECORD` naming a file, the claims the `keycloak` profile relies on and the
provider-side disable result are written there (names and markers only, never a token).
"""

import html
import json
import os
import re
import time
from collections.abc import Callable, Iterator
from datetime import timedelta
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
import jwt  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from gawe.admin import commands  # noqa: E402
from gawe.api.app import create_app  # noqa: E402
from gawe.api.background import InlineBackground  # noqa: E402
from gawe.api.wiring import assemble, memory_stores  # noqa: E402
from gawe.auth.authenticator import OidcAuthenticator  # noqa: E402
from gawe.auth.flow import SignInFlow  # noqa: E402
from gawe.auth.linking import SignInRefused, find_service  # noqa: E402
from gawe.auth.oidc.errors import TokenRejected  # noqa: E402
from gawe.auth.oidc.machine import (  # noqa: E402
    MachineExpectation,
    MachineProfile,
    check_machine_token,
)
from gawe.auth.providers import connect, parse_providers  # noqa: E402
from gawe.auth.roles import DatabaseRoleResolver  # noqa: E402
from gawe.auth.sessions import SessionPolicy, SessionStore  # noqa: E402
from gawe.db.people_store import PostgresPeople  # noqa: E402
from gawe.llm.fake import FakeProvider  # noqa: E402
from tests.api_bundle import bundle  # noqa: E402
from tests.contract.conftest import TENANT, pg_engine  # noqa: E402, F401
from tests.engine_flow import EMAIL_PLAN  # noqa: E402
from tests.helpers import signer  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
REALM = json.loads((ROOT / "keycloak" / "gawe-realm.json").read_text(encoding="utf-8"))
ISSUER = "http://localhost:8080/realms/gawe"
CALLBACK = "http://localhost:3000/auth/callback/keycloak"
ADMIN = "http://localhost:8080/admin/realms/gawe"
START = {"objective": "Review and email counsel", "profile": "contract_review"}
SECRETS = {c["clientId"]: c["secret"] for c in REALM["clients"] if "secret" in c}
PASSWORDS = {
    u["username"]: u["credentials"][0]["value"] for u in REALM["users"] if "credentials" in u
}
EMAILS = {u["username"]: u["email"] for u in REALM["users"] if "email" in u}


def record(key: str, value: Any) -> None:
    path = os.environ.get("GAWE_OIDC_LIVE_RECORD")
    if not path:
        return
    file = Path(path)
    data = json.loads(file.read_text()) if file.exists() else {}
    data[key] = value
    file.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")


# -- Keycloak, as a browser and as its admin API ------------------------------------------------


class Browser(httpx.Client):
    """Keeps cookies like a browser on http://localhost, which counts as a secure context:
    Keycloak marks its login cookies Secure even over http, and httpx alone wouldn't send them
    back."""

    def request(self, *args: Any, **kwargs: Any) -> httpx.Response:
        response = super().request(*args, **kwargs)
        for cookie in self.cookies.jar:
            cookie.secure = False
        return response


def login_form(page: str) -> str:
    match = re.search(r'<form[^>]*id="kc-form-login"[^>]*action="([^"]+)"', page)
    assert match, "Keycloak's login form wasn't shown"
    return html.unescape(match.group(1))


def follow_to_callback(browser: httpx.Client, response: httpx.Response) -> httpx.Response | str:
    """Follows Keycloak's own redirects; returns the callback address it sends the browser to,
    or the last Keycloak page when it stops there."""
    for _ in range(10):
        location = response.headers.get("location")
        if response.status_code not in (302, 303) or not location:
            return response
        if location.startswith(CALLBACK):
            return str(location)
        response = browser.get(location)
    raise AssertionError("too many redirects")


def sign_in_at_keycloak(browser: httpx.Client, authorization_url: str, user: str) -> str:
    """The browser's part: opens the authorization URL, fills in the login form if Keycloak
    shows it, and returns the callback address Keycloak sends the browser to."""
    reached = follow_to_callback(browser, browser.get(authorization_url))
    if isinstance(reached, str):
        return reached  # Keycloak's session signed them in without the form
    reached = follow_to_callback(
        browser,
        browser.post(
            login_form(reached.text),
            data={"username": user, "password": PASSWORDS[user], "credentialId": ""},
        ),
    )
    assert isinstance(reached, str), f"no code from Keycloak (page {reached.status_code})"
    return reached


def client_token(client: str, scope: str | None = None) -> str:
    response = httpx.post(
        f"{ISSUER}/protocol/openid-connect/token",
        data={"grant_type": "client_credentials", **({"scope": scope} if scope else {})},
        auth=(client, SECRETS[client]),
        timeout=10,
    )
    response.raise_for_status()
    return str(response.json()["access_token"])


def admin_headers() -> dict[str, str]:
    # Keycloak 26.8's admin API needs the kc-admin-api scope (and the audience it adds).
    return {"Authorization": f"Bearer {client_token('gawe-live-admin', 'kc-admin-api')}"}


def keycloak_user(user: str) -> dict[str, Any]:
    found = httpx.get(
        f"{ADMIN}/users",
        params={"username": user, "exact": "true"},
        headers=admin_headers(),
        timeout=10,
    )
    found.raise_for_status()
    (account,) = found.json()
    return dict(account)


def set_enabled_at_keycloak(user: str, enabled: bool) -> None:
    account = keycloak_user(user)
    httpx.put(
        f"{ADMIN}/users/{account['id']}",
        json={"enabled": enabled},
        headers=admin_headers(),
        timeout=10,
    ).raise_for_status()


def set_first_name_at_keycloak(user: str, first_name: str) -> None:
    """As an admin: the whole user back, with only the first name changed."""
    account = keycloak_user(user)
    httpx.put(
        f"{ADMIN}/users/{account['id']}",
        json={**account, "firstName": first_name},
        headers=admin_headers(),
        timeout=10,
    ).raise_for_status()


def claims(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    return jwt.get_unverified_header(token), jwt.decode(token, options={"verify_signature": False})


# -- GAWE, in this process ----------------------------------------------------------------------


class Gawe:
    def __init__(self, engine: Any, policy: SessionPolicy | None = None) -> None:
        self.engine = engine
        configs = parse_providers(
            {
                "providers": [
                    {
                        "name": "keycloak",
                        "display_name": "Keycloak",
                        "issuer": ISSUER,
                        "client_id": "gawe-ui",
                        "client_secret_env": "KC_SECRET",
                        "redirect_uri": CALLBACK,
                        "tenant_id": TENANT,
                        "machine_profile": "keycloak",
                        "api_audience": "gawe-api",
                    }
                ]
            },
            {"KC_SECRET": SECRETS["gawe-ui"]},
        )
        self.providers = connect(configs, httpx.Client())
        self.sessions = SessionStore(engine, policy or SessionPolicy())
        self.flow = SignInFlow(engine, self.providers, self.sessions, httpx.Client())
        auth = OidcAuthenticator(
            engine, self.sessions, self.providers, DatabaseRoleResolver(engine)
        )
        self.auth = auth
        b, _ = bundle()
        service = assemble(
            b,
            stores=memory_stores(),
            signer=signer(),
            provider=FakeProvider([EMAIL_PLAN] * 20),
            background=InlineBackground(),
        )
        # The real stream bounds: a recheck every 5 seconds, a poll every second.
        self.http = TestClient(
            create_app(
                service=service,
                authenticator=auth,
                sign_in=self.flow,
                people=PostgresPeople(engine),  # as gawe.api.main wires it
            )
        )

    def sign_in(self, browser: httpx.Client, user: str) -> str:
        started = self.http.post("/v1/auth/oidc/start", json={"provider": "keycloak"}).json()
        callback = sign_in_at_keycloak(browser, started["authorization_url"], user)
        query = {k: v[0] for k, v in parse_qs(urlsplit(callback).query).items()}
        assert query["state"] == started["state"]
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

    @staticmethod
    def h(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}


@pytest.fixture(scope="module")
def invited(pg_engine: Any) -> Any:  # noqa: F811
    commands.invite(
        pg_engine, TENANT, EMAILS["alice"], roles=["case_manager"], allow_no_governing_pair=True
    )
    commands.invite(
        pg_engine, TENANT, EMAILS["bob"], roles=["legal_reviewer"], allow_no_governing_pair=True
    )
    for client in ("gawe-script-a", "gawe-script-b"):
        commands.add_service(
            pg_engine,
            TENANT,
            issuer=ISSUER,
            subject=claims(client_token(client))[1]["sub"],
            client_id=client,
            display_name=client,
            roles=["case_manager"],
        )
    return pg_engine


@pytest.fixture(scope="module")
def gawe(invited: Any) -> Gawe:
    return Gawe(invited)


@pytest.fixture
def browser() -> Iterator[httpx.Client]:
    with Browser(timeout=10) as client:  # its own cookies: one browser
        yield client


# -- the tests ----------------------------------------------------------------------------------


def test_a_full_sign_in_and_the_second_person_approves(gawe: Gawe, browser: httpx.Client) -> None:
    alice = gawe.sign_in(browser, "alice")
    assert gawe.http.get("/v1/me", headers=gawe.h(alice)).json()["roles"] == ["case_manager"]
    run_id = gawe.http.post("/v1/runs", json=START, headers=gawe.h(alice)).json()["run_id"]
    with Browser(timeout=10) as other_browser:
        bob = gawe.sign_in(other_browser, "bob")
    (item,) = gawe.http.get("/v1/approvals", headers=gawe.h(bob)).json()
    decided = gawe.http.post(
        f"/v1/approvals/{item['approval_id']}/decision",
        json={"decision": "approved", "action_hash": item["action_hash"]},
        headers=gawe.h(bob),
    )
    assert decided.status_code == 200
    assert gawe.http.get(f"/v1/runs/{run_id}", headers=gawe.h(alice)).json()["status"] == (
        "completed"
    )


def test_the_keycloak_profile_holds_for_real_tokens(gawe: Gawe, browser: httpx.Client) -> None:
    provider = gawe.providers["keycloak"]
    expect = MachineExpectation(ISSUER, "gawe-api", MachineProfile.KEYCLOAK)
    service = client_token("gawe-script-a")
    header, body = claims(service)
    accepted = check_machine_token(service, expect, provider.keys)
    assert accepted.client_id == "gawe-script-a" and body["typ"] == "Bearer"

    # A person's access token, from a code exchange of the test's own: the profile accepts it
    # (the realm puts gawe-api in its audience), and the registration refuses it.
    started = gawe.flow.start("keycloak")
    callback = sign_in_at_keycloak(browser, started.authorization_url, "alice")
    code = parse_qs(urlsplit(callback).query)["code"][0]
    exchanged = httpx.post(
        provider.metadata.token_endpoint,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "code_verifier": _verifier_for(gawe, started.state),
        },
        auth=("gawe-ui", SECRETS["gawe-ui"]),
        timeout=10,
    ).json()
    person = exchanged["access_token"]
    p_header, p_body = claims(person)
    as_machine = check_machine_token(person, expect, provider.keys)
    with pytest.raises(SignInRefused):
        find_service(
            gawe.engine,
            issuer=ISSUER,
            subject=as_machine.subject,
            client_id=as_machine.client_id,
        )
    assert gawe.http.get("/v1/me", headers=gawe.h(person)).status_code == 401
    id_header, id_body = claims(exchanged["id_token"])
    with pytest.raises(TokenRejected) as id_refused:  # its audience is the UI's client
        check_machine_token(exchanged["id_token"], expect, provider.keys)
    assert id_refused.value.code in {"audience", "type"}
    record(
        "keycloak_profile",
        {
            "service_token": {
                "header_typ": header.get("typ"),
                "typ": body.get("typ"),
                "azp": body.get("azp"),
                "client_id_claim": body.get("client_id"),
                "aud": body.get("aud"),
                "sub_is_service_account": body.get("preferred_username", "").startswith(
                    "service-account-"
                ),
            },
            "person_access_token": {
                "header_typ": p_header.get("typ"),
                "typ": p_body.get("typ"),
                "azp": p_body.get("azp"),
                "aud": p_body.get("aud"),
                "refused_by": "registration (registered as a person)",
            },
            "id_token": {
                "header_typ": id_header.get("typ"),
                "typ": id_body.get("typ"),
                "refused_as_machine_token": id_refused.value.code,
            },
        },
    )


def _verifier_for(gawe: Gawe, state: str) -> str:
    """The test's own exchange needs the stored verifier (the API never hands it out)."""
    import hashlib

    from sqlalchemy import text

    with gawe.engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT code_verifier FROM oidc_sign_ins WHERE state_sha256 = :s"),
                {"s": hashlib.sha256(state.encode()).hexdigest()},
            ).scalar_one()
        )


def test_a_script_runs_and_the_other_script_cannot_see_it(gawe: Gawe) -> None:
    a, b = client_token("gawe-script-a"), client_token("gawe-script-b")
    run = gawe.http.post("/v1/runs", json=START, headers=gawe.h(a))
    assert run.status_code == 201
    run_id = run.json()["run_id"]
    assert gawe.http.get(f"/v1/runs/{run_id}", headers=gawe.h(a)).status_code == 200
    assert gawe.http.get(f"/v1/runs/{run_id}", headers=gawe.h(b)).status_code == 404
    assert gawe.http.post(f"/v1/runs/{run_id}/cancel", headers=gawe.h(b)).status_code == 404
    assert all(r["run_id"] != run_id for r in gawe.http.get("/v1/runs", headers=gawe.h(b)).json())
    assert gawe.http.get("/v1/approvals", headers=gawe.h(a)).status_code == 403


def _seconds_until_stream_ends(
    gawe: Gawe, token: str, run_id: str, act: Callable[[], Any]
) -> float:
    with gawe.http.stream("GET", f"/v1/runs/{run_id}/events", headers=gawe.h(token)) as r:
        assert r.status_code == 200
        lines = r.iter_lines()
        assert next(lines).startswith("id: ")
        act()
        acted = time.monotonic()
        rest = "\n".join(lines)
    assert '"signed_out"' in rest
    return time.monotonic() - acted


def test_sign_out_and_disable_end_an_open_stream_within_the_bound(
    gawe: Gawe, browser: httpx.Client
) -> None:
    alice = gawe.sign_in(browser, "alice")
    run_id = gawe.http.post("/v1/runs", json=START, headers=gawe.h(alice)).json()["run_id"]
    after_sign_out = _seconds_until_stream_ends(
        gawe, alice, run_id, lambda: gawe.flow.sign_out(alice)
    )
    alice = gawe.sign_in(browser, "alice")  # Keycloak's session: no form this time
    try:
        after_disable = _seconds_until_stream_ends(
            gawe,
            alice,
            run_id,
            lambda: commands.disable(
                gawe.engine, TENANT, EMAILS["alice"], allow_no_governing_pair=True
            ),
        )
        assert gawe.http.get("/v1/me", headers=gawe.h(alice)).status_code == 401
    finally:
        commands.enable(gawe.engine, TENANT, EMAILS["alice"], allow_no_governing_pair=True)
    record("stream_end_seconds", {"sign_out": after_sign_out, "disable": after_disable})
    assert after_sign_out <= 6.5 and after_disable <= 6.5


def test_provider_side_disable_is_recorded(invited: Any, browser: httpx.Client) -> None:
    """D9: GAWE doesn't hear about a disable at the provider. After the short GAWE session
    ends, can the person sign in again through the Keycloak session they still hold?"""
    gawe = Gawe(invited, SessionPolicy(absolute=timedelta(seconds=5)))
    alice = gawe.sign_in(browser, "alice")
    set_enabled_at_keycloak("alice", False)
    try:
        assert gawe.http.get("/v1/me", headers=gawe.h(alice)).status_code == 200  # still valid
        time.sleep(6)
        assert gawe.http.get("/v1/me", headers=gawe.h(alice)).status_code == 401  # expired
        started = gawe.http.post("/v1/auth/oidc/start", json={"provider": "keycloak"}).json()
        reached = follow_to_callback(browser, browser.get(started["authorization_url"]))
        if isinstance(reached, str):
            query = {k: v[0] for k, v in parse_qs(urlsplit(reached).query).items()}
            finished = gawe.http.post(
                "/v1/auth/oidc/finish",
                json={"provider": "keycloak", **{k: query[k] for k in ("code", "state", "iss")}},
            )
            outcome = f"keycloak issued a code; GAWE answered {finished.status_code}"
        else:
            shown = "login form" if 'id="kc-form-login"' in reached.text else "an error page"
            outcome = f"keycloak refused: it showed {shown} ({reached.status_code}), no code"
    finally:
        set_enabled_at_keycloak("alice", True)
    record("provider_side_disable", outcome)
    print(f"provider-side disable: {outcome}")
    assert "refused" in outcome or "GAWE answered" in outcome


# -- M36: names --------------------------------------------------------------------------------


def _first_name(user: str) -> str:
    return str(keycloak_user(user)["firstName"])


def test_a_rename_at_keycloak_shows_at_the_next_sign_in(
    invited: Any, browser: httpx.Client
) -> None:
    """M36 D1: the name comes from the ID token at each sign-in; a session already open keeps
    the name it was shown until the person signs in again."""
    gawe = Gawe(invited)
    original = _first_name("bob")
    full = lambda first: f"{first} {keycloak_user('bob')['lastName']}"  # noqa: E731
    bob = gawe.sign_in(browser, "bob")
    me = gawe.http.get("/v1/me", headers=gawe.h(bob)).json()
    assert (me["name"], me["email"]) == (full(original), EMAILS["bob"])
    set_first_name_at_keycloak("bob", "Robert")
    try:
        renamed = gawe.sign_in(browser, "bob")  # Keycloak's session: no form, a fresh ID token
        assert gawe.http.get("/v1/me", headers=gawe.h(renamed)).json()["name"] == full("Robert")
        (shown,) = gawe.http.get(
            "/v1/people", params={"id": me["user_id"]}, headers=gawe.h(bob)
        ).json()
        assert shown["name"] == full("Robert")  # D6: a page shows the current name
    finally:
        set_first_name_at_keycloak("bob", original)
    record("rename_at_next_sign_in", True)


def account_console_token(browser: httpx.Client, user: str) -> str:
    """A person's token from Keycloak's own account console client (public, with PKCE): what
    their browser holds when they edit their account at Keycloak."""
    import base64
    import hashlib
    import secrets

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    console = f"{ISSUER}/account/"
    query = {
        "client_id": "account-console",
        "redirect_uri": console,
        "response_type": "code",
        "scope": "openid",
        "state": secrets.token_urlsafe(16),
        "code_challenge": challenge.decode().rstrip("="),
        "code_challenge_method": "S256",
    }
    response = browser.get(f"{ISSUER}/protocol/openid-connect/auth", params=query)
    if response.status_code == 200:
        response = browser.post(
            login_form(response.text),
            data={"username": user, "password": PASSWORDS[user], "credentialId": ""},
        )
    location = response.headers.get("location", "")
    assert location.startswith(console), f"no code from Keycloak (page {response.status_code})"
    code = parse_qs(urlsplit(location).query)["code"][0]
    exchanged = httpx.post(
        f"{ISSUER}/protocol/openid-connect/token",
        data={
            "grant_type": "authorization_code",
            "client_id": "account-console",
            "code": code,
            "redirect_uri": console,
            "code_verifier": verifier,
        },
        timeout=10,
    )
    exchanged.raise_for_status()
    return str(exchanged.json()["access_token"])


def test_the_realm_refuses_a_persons_own_name_change(browser: httpx.Client) -> None:
    """M36 D9: the test realm lets only an admin change a name, so a person can't rename
    themself through Keycloak's account API (and so in GAWE)."""
    token = account_console_token(browser, "alice")
    account = f"{ISSUER}/account"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    own = httpx.get(account, headers=headers, timeout=10)
    assert own.status_code == 200, own.text  # the token may use the account API at all
    before = own.json()
    changed = httpx.post(
        account, json={**before, "firstName": "Mallory"}, headers=headers, timeout=10
    )
    assert _first_name("alice") == before["firstName"]
    assert changed.status_code == 400, changed.text
    record("self_rename", {"status": changed.status_code, "answer": changed.json()})
