"""M32 S4: OIDC mode end to end over HTTP, against a real Postgres, with test issuers acting as
the providers (design D1, D2, D7).

Skipped unless GAWE_TEST_DATABASE_URL is set (see conftest). Runs use the in-memory stores; the
sign-in requests, links, sessions and services are in the module's Postgres schema.
"""

import base64
import json
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

pytest.importorskip("sqlalchemy")
pytest.importorskip("psycopg")
pytest.importorskip("fastapi")
pytest.importorskip("jwt")

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from gawe.admin import commands  # noqa: E402
from gawe.api.app import create_app  # noqa: E402
from gawe.api.background import InlineBackground  # noqa: E402
from gawe.api.wiring import assemble, memory_stores  # noqa: E402
from gawe.auth.authenticator import OidcAuthenticator  # noqa: E402
from gawe.auth.flow import SignInFailed, SignInFlow, code_challenge  # noqa: E402
from gawe.auth.linking import SignedIn  # noqa: E402
from gawe.auth.providers import connect, parse_providers  # noqa: E402
from gawe.auth.roles import DatabaseRoleResolver  # noqa: E402
from gawe.auth.sessions import SessionPolicy, SessionStore  # noqa: E402
from gawe.db.people_store import PostgresPeople  # noqa: E402
from gawe.llm.fake import FakeProvider  # noqa: E402
from tests.api_bundle import bundle  # noqa: E402
from tests.contract.conftest import TENANT  # noqa: E402
from tests.contract.test_postgres_concurrency import race  # noqa: E402
from tests.engine_flow import EMAIL_PLAN  # noqa: E402
from tests.helpers import signer  # noqa: E402
from tests.oidc_issuer import API_AUDIENCE, CLIENT_ID, ISSUER, TestIssuer  # noqa: E402

OTHER_ISSUER = "https://idp2.example.test/realms/other"
OTHER_TENANT = "00000000-0000-0000-0000-0000000000c3"
SECRET = "client-secret-one"
REDIRECT = "https://gawe.example.test/auth/callback/acme"
START = {"objective": "Review and email counsel", "profile": "contract_review"}


class Clock:
    """Real time plus an offset, so ID tokens signed now check against it."""

    def __init__(self) -> None:
        self.offset = timedelta(0)

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def advance(self, **kw: float) -> None:
        self.offset += timedelta(**kw)


class Env:
    def __init__(
        self, engine: Any, *, iss_supported: bool = True, refused_return: str | None = None
    ) -> None:
        self.engine = engine
        self.clock = Clock()
        self.idp = TestIssuer()
        self.other = TestIssuer(OTHER_ISSUER)
        if not iss_supported:
            self.idp.metadata_overrides = {"authorization_response_iss_parameter_supported": False}
        configs = parse_providers(
            {
                "providers": [
                    {
                        "name": "acme",
                        "display_name": "Acme sign-in",
                        "issuer": ISSUER,
                        "client_id": CLIENT_ID,
                        "client_secret_env": "ACME_SECRET",
                        "redirect_uri": REDIRECT,
                        "tenant_id": TENANT,
                        "machine_profile": "rfc9068",
                        "api_audience": API_AUDIENCE,
                    }
                    | ({"refused_return_uri": refused_return} if refused_return else {}),
                    {
                        "name": "other",
                        "display_name": "Other",
                        "issuer": OTHER_ISSUER,
                        "client_id": "other-ui",
                        "client_secret_env": "OTHER_SECRET",
                        "redirect_uri": "https://gawe.example.test/auth/callback/other",
                        "tenant_id": OTHER_TENANT,
                        "token_auth": "client_secret_post",
                    },
                ]
            },
            {"ACME_SECRET": SECRET, "OTHER_SECRET": "client-secret-two"},
        )

        def route(request: httpx.Request) -> httpx.Response:
            for idp in (self.idp, self.other):
                if str(request.url).startswith(idp.issuer + "/"):
                    return idp.transport().handle_request(request)
            return httpx.Response(404)

        client = httpx.Client(transport=httpx.MockTransport(route))
        providers = connect(configs, client)
        self.sessions = SessionStore(engine, SessionPolicy(), self.clock)
        self.flow = SignInFlow(engine, providers, self.sessions, client)
        self.auth = OidcAuthenticator(
            engine, self.sessions, providers, DatabaseRoleResolver(engine)
        )
        b, _ = bundle()
        service = assemble(
            b,
            stores=memory_stores(),
            signer=signer(),
            provider=FakeProvider([EMAIL_PLAN] * 20),
            background=InlineBackground(),
        )
        self.app = create_app(
            service=service,
            authenticator=self.auth,
            sign_in=self.flow,
            poll_interval=0.01,
            recheck_interval=0.05,
            recheck_timeout=1.0,
            max_stream_seconds=10,  # a broken recheck fails the stream tests instead of hanging
            clock=self.clock,
            people=PostgresPeople(engine),  # as main.py wires it on Postgres (M36)
        )
        self.http = TestClient(self.app)

    # -- a person's sign-in ------------------------------------------------------------

    def begin(self, provider: str = "acme") -> dict[str, str]:
        r = self.http.post("/v1/auth/oidc/start", json={"provider": provider})
        assert r.status_code == 200, r.text
        url = r.json()["authorization_url"]
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert query["state"] == r.json()["state"]
        return query

    def answer(self, query: dict[str, str], idp: TestIssuer | None = None, **claims: Any) -> None:
        idp = idp or self.idp

        def handle(request: httpx.Request) -> httpx.Response:
            token = idp.sign(idp.id_claims(nonce=query["nonce"], **claims))
            return httpx.Response(200, json={"id_token": token, "token_type": "Bearer"})

        idp.token_handler = handle

    def finish(
        self, query: dict[str, str], provider: str = "acme", iss: str | None = ISSUER
    ) -> Any:
        body: dict[str, Any] = {"provider": provider, "code": "code-1", "state": query["state"]}
        if iss is not None:
            body["iss"] = iss
        return self.http.post("/v1/auth/oidc/finish", json=body)

    def sign_in(self, email: str, subject: str) -> str:
        query = self.begin()
        self.answer(query, sub=subject, email=email)
        r = self.finish(query)
        assert r.status_code == 200, r.text
        return str(r.json()["session_token"])

    @staticmethod
    def h(token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    # -- a script's token ---------------------------------------------------------------

    def machine_token(self, subject: str, client: str = "script-a", **claims: Any) -> str:
        return self.idp.sign(
            self.idp.access_claims(sub=subject, client_id=client, jti=uuid.uuid4().hex, **claims),
            headers={"typ": "at+jwt"},
        )


@pytest.fixture
def engine(pg_engine: Any) -> Any:
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO tenants (id, name) VALUES (CAST(:t AS uuid), 'oidc-other') "
                "ON CONFLICT DO NOTHING"
            ),
            {"t": OTHER_TENANT},
        )
    return pg_engine


@pytest.fixture
def env(engine: Any) -> Iterator[Env]:
    e = Env(engine)
    yield e
    e.http.close()


def unique(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def invite(engine: Any, roles: tuple[str, ...] = ("case_manager",)) -> tuple[str, str]:
    email = f"{unique('p')}@example.test"
    return email, commands.invite(engine, TENANT, email, roles=roles, allow_no_governing_pair=True)


def refused(r: Any) -> bool:
    return bool(r.status_code == 401 and r.json()["error"]["code"] == "sign_in_refused")


# -- the sign-in flow ------------------------------------------------------------------------


def test_providers_are_listed_without_signing_in(env: Env) -> None:
    # Each with the provider's own sign-out page, for the page shown after GAWE's sign-out.
    assert env.http.get("/v1/auth/providers").json() == [
        {
            "name": "acme",
            "display_name": "Acme sign-in",
            "signout_url": f"{ISSUER}/logout?client_id={CLIENT_ID}",
        },
        {
            "name": "other",
            "display_name": "Other",
            "signout_url": f"{OTHER_ISSUER}/logout?client_id=other-ui",
        },
    ]
    assert env.http.post("/v1/auth/oidc/start", json={"provider": "nope"}).status_code == 404


def test_a_full_sign_in(env: Env) -> None:
    email, user = invite(env.engine)
    query = env.begin()
    assert query["response_type"] == "code" and query["client_id"] == CLIENT_ID
    assert query["redirect_uri"] == REDIRECT and query["code_challenge_method"] == "S256"
    assert {"openid", "email", "profile"} <= set(query["scope"].split())
    env.answer(query, sub=unique("s"), email=email.upper())  # the invite matches in any case
    r = env.finish(query)
    assert r.status_code == 200, r.text
    token = r.json()["session_token"]
    assert token.startswith("gs_") and len(token) == 46
    me = env.http.get("/v1/me", headers=env.h(token)).json()
    # M36: no name in the ID token or the invite; the email is the invite's, as invited.
    assert me == {
        "user_id": user,
        "tenant_id": TENANT,
        "roles": ["case_manager"],
        "name": None,
        "email": email,
    }


def test_the_code_exchange_carries_the_stored_address_verifier_and_client(env: Env) -> None:
    email, _ = invite(env.engine)
    query = env.begin()
    env.answer(query, sub=unique("s"), email=email)
    assert env.finish(query).status_code == 200
    (request,) = env.idp.token_requests
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    assert form["grant_type"] == "authorization_code" and form["code"] == "code-1"
    assert form["redirect_uri"] == REDIRECT
    assert code_challenge(form["code_verifier"]) == query["code_challenge"]
    assert "client_secret" not in form
    basic = base64.b64decode(request.headers["authorization"].removeprefix("Basic ")).decode()
    assert basic == f"{CLIENT_ID}:{SECRET}"


def test_client_secret_post_sends_the_secret_in_the_form(env: Env) -> None:
    query = env.begin("other")
    env.answer(query, idp=env.other, aud="other-ui", sub=unique("s"), email="x@example.test")
    env.finish(query, provider="other", iss=OTHER_ISSUER)  # nobody invited: refused after
    (request,) = env.other.token_requests
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    assert form["client_id"] == "other-ui" and form["client_secret"] == "client-secret-two"
    assert "authorization" not in request.headers


def test_a_replayed_state_is_refused(env: Env) -> None:
    email, _ = invite(env.engine)
    query = env.begin()
    env.answer(query, sub=unique("s"), email=email)
    assert env.finish(query).status_code == 200
    assert refused(env.finish(query))
    assert len(env.idp.token_requests) == 1  # the replay never reached the provider


def test_an_expired_request_is_refused(env: Env) -> None:
    email, _ = invite(env.engine)
    query = env.begin()
    env.answer(query, sub=unique("s"), email=email)
    env.clock.advance(minutes=11)
    assert refused(env.finish(query))
    assert env.idp.token_requests == []


def test_a_request_finished_at_another_provider_is_refused(env: Env) -> None:
    email, _ = invite(env.engine)
    query = env.begin("acme")
    env.answer(query, sub=unique("s"), email=email)
    assert refused(env.finish(query, provider="other", iss=OTHER_ISSUER))
    assert env.idp.token_requests == [] and env.other.token_requests == []


def test_iss_missing_where_advertised_or_wrong_is_refused_before_the_exchange(env: Env) -> None:
    email, _ = invite(env.engine)
    for iss in (None, OTHER_ISSUER, ISSUER + "/"):
        query = env.begin()
        env.answer(query, sub=unique("s"), email=email)
        assert refused(env.finish(query, iss=iss)), iss
    assert env.idp.token_requests == []


def test_iss_may_be_absent_when_the_provider_doesnt_advertise_it(engine: Any) -> None:
    env = Env(engine, iss_supported=False)
    email, _ = invite(engine)
    query = env.begin()
    env.answer(query, sub=unique("s"), email=email)
    assert env.finish(query, iss=None).status_code == 200
    # Present anyway, it is still checked.
    query = env.begin()
    env.answer(query, sub=unique("s"), email=email)
    assert refused(env.finish(query, iss=OTHER_ISSUER))


def test_two_parallel_finishes_with_one_state_exactly_one_wins(env: Env) -> None:
    for _ in range(5):
        email, _ = invite(env.engine)
        query = env.begin()
        env.answer(query, sub=unique("s"), email=email)
        results = race(
            2,
            lambda _n: env.flow.finish(  # noqa: B023 - race() runs it now
                "acme",
                code="code-1",
                state=query["state"],  # noqa: B023 - race() runs it now
                iss=ISSUER,
            ),
        )
        assert sorted(type(r).__name__ for r in results) == ["SignInFailed", "SignedIn"]
        failed = next(r for r in results if isinstance(r, SignInFailed))
        assert failed.code == "sign_in_request"


@pytest.mark.parametrize(
    ("claims", "code"),
    [
        ({"nonce": "another-nonce"}, "id_token_nonce"),
        ({"aud": "someone-else"}, "id_token_audience"),
        ({"email_verified": False}, "email_unverified"),
        ({"email_verified": "true"}, "email_unverified"),
    ],
)
def test_bad_id_tokens_and_unverified_email_are_refused(
    env: Env, claims: dict[str, Any], code: str, caplog: Any
) -> None:
    email, _ = invite(env.engine)
    query = env.begin()
    env.idp.token_handler = lambda _r: httpx.Response(
        200,
        json={
            "id_token": env.idp.sign(
                env.idp.id_claims(**({"nonce": query["nonce"], "email": email} | claims))
            )
        },
    )
    with caplog.at_level("INFO", logger="gawe.auth"):
        assert refused(env.finish(query))
    assert f"sign-in refused: {code}" in caplog.text


def test_nobody_invited_and_a_disabled_person_are_refused(env: Env) -> None:
    query = env.begin()
    env.answer(query, sub=unique("s"), email=f"{unique('nobody')}@example.test")
    assert refused(env.finish(query))
    email, _ = invite(env.engine)
    commands.disable(env.engine, TENANT, email, allow_no_governing_pair=True)
    query = env.begin()
    env.answer(query, sub=unique("s"), email=email)
    assert refused(env.finish(query))


def test_an_invite_in_another_tenant_does_not_sign_in_here(env: Env) -> None:
    email = f"{unique('p')}@example.test"
    commands.invite(env.engine, OTHER_TENANT, email, allow_no_governing_pair=True)
    query = env.begin("acme")  # acme signs in to TENANT only
    env.answer(query, sub=unique("s"), email=email)
    assert refused(env.finish(query))


REFUSED_RETURN = "https://gawe.example.test/login/refused"


def issue(env: Env, query: dict[str, str], **claims: Any) -> list[str]:
    """Answers the code exchange with an ID token and keeps the token it sent."""
    sent: list[str] = []

    def handle(_request: httpx.Request) -> httpx.Response:
        token = env.idp.sign(env.idp.id_claims(nonce=query["nonce"], **claims))
        sent.append(token)
        return httpx.Response(200, json={"id_token": token, "token_type": "Bearer"})

    env.idp.token_handler = handle
    return sent


def test_a_refused_person_is_sent_to_the_providers_sign_out_when_it_opted_in(
    engine: Any, caplog: Any
) -> None:
    env = Env(engine, refused_return=REFUSED_RETURN)
    try:
        query = env.begin()
        sent = issue(env, query, sub=unique("s"), email=f"{unique('nobody')}@example.test")
        with caplog.at_level("INFO", logger="gawe.auth"):
            r = env.finish(query)
        assert refused(r)
        assert "sign-in refused: not_invited" in caplog.text
        url = urlsplit(r.json()["error"]["signout_url"])
        assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/logout"
        assert {k: v[0] for k, v in parse_qs(url.query).items()} == {
            "id_token_hint": sent[0],
            "client_id": CLIENT_ID,
            "post_logout_redirect_uri": REFUSED_RETURN,
        }
        assert set(r.json()["error"]) == {"code", "message", "signout_url"}  # never the reason
    finally:
        env.http.close()


def test_without_the_opt_in_a_refusal_carries_no_sign_out_address(env: Env) -> None:
    query = env.begin()
    env.answer(query, sub=unique("s"), email=f"{unique('nobody')}@example.test")
    r = env.finish(query)
    assert refused(r) and "signout_url" not in r.json()["error"]


def test_a_token_that_failed_its_checks_never_comes_back_as_a_hint(engine: Any) -> None:
    env = Env(engine, refused_return=REFUSED_RETURN)
    try:
        email, _ = invite(env.engine)
        query = env.begin()
        env.idp.token_handler = lambda _r: httpx.Response(
            200,
            json={"id_token": env.idp.sign(env.idp.id_claims(nonce="another", email=email))},
        )
        r = env.finish(query)
        assert refused(r) and "signout_url" not in r.json()["error"]
        query = env.begin()  # nor a refusal before any token, such as a replayed state
        r = env.finish({"state": "not-a-request-we-made"})
        assert refused(r) and "signout_url" not in r.json()["error"]
    finally:
        env.http.close()


def test_a_token_endpoint_failure_is_refused(env: Env) -> None:
    invite(env.engine)
    query = env.begin()
    env.idp.token_handler = lambda _r: httpx.Response(400, json={"error": "invalid_grant"})
    assert refused(env.finish(query))
    query = env.begin()
    env.idp.token_handler = lambda _r: httpx.Response(200, json={"access_token": "x"})
    assert refused(env.finish(query))


def test_refused_finishes_count_against_the_throttle(engine: Any) -> None:
    from gawe.api.throttle import FailureThrottle

    env = Env(engine)
    app = create_app(
        service=_service(),
        authenticator=env.auth,
        sign_in=env.flow,
        throttle=FailureThrottle(limit=2, window_seconds=60),
    )
    http = TestClient(app)
    body = {"provider": "acme", "code": "c", "state": "made-up"}
    codes = [http.post("/v1/auth/oidc/finish", json=body).status_code for _ in range(3)]
    assert codes == [401, 401, 429]


def _service() -> Any:
    b, _ = bundle()
    return assemble(
        b,
        stores=memory_stores(),
        signer=signer(),
        provider=FakeProvider([]),
        background=InlineBackground(),
    )


# -- sessions --------------------------------------------------------------------------------


def test_sign_out_ends_the_session(env: Env) -> None:
    email, _ = invite(env.engine)
    token = env.sign_in(email, unique("s"))
    assert env.http.get("/v1/me", headers=env.h(token)).status_code == 200
    assert env.http.post("/v1/auth/signout", headers=env.h(token)).status_code == 204
    assert env.http.get("/v1/me", headers=env.h(token)).status_code == 401
    # Always 204: signing out again, or with nothing, says nothing.
    assert env.http.post("/v1/auth/signout", headers=env.h(token)).status_code == 204
    assert env.http.post("/v1/auth/signout").status_code == 204


def test_absolute_expiry_even_when_in_use(env: Env) -> None:
    email, _ = invite(env.engine)
    token = env.sign_in(email, unique("s"))
    for _ in range(2):  # used every 20 minutes: never idle
        env.clock.advance(minutes=20)
        assert env.http.get("/v1/me", headers=env.h(token)).status_code == 200
    env.clock.advance(minutes=21)  # 61 minutes after sign-in
    assert env.http.get("/v1/me", headers=env.h(token)).status_code == 401


def test_idle_expiry(env: Env) -> None:
    email, _ = invite(env.engine)
    token = env.sign_in(email, subject := unique("s"))
    env.clock.advance(minutes=31)
    assert env.http.get("/v1/me", headers=env.h(token)).status_code == 401
    # Provider tokens are also checked against real time (PyJWT), so sign in again at it.
    env.clock.offset = timedelta(0)
    again = env.sign_in(email, subject)
    assert env.http.get("/v1/me", headers=env.h(again)).status_code == 200


def test_disable_refuses_the_next_request(env: Env) -> None:
    email, _ = invite(env.engine)
    token = env.sign_in(email, unique("s"))
    commands.disable(env.engine, TENANT, email, allow_no_governing_pair=True)
    assert env.http.get("/v1/me", headers=env.h(token)).status_code == 401


def test_roles_come_from_the_database_each_request(env: Env) -> None:
    email, _ = invite(env.engine, roles=())
    token = env.sign_in(email, unique("s"))
    assert env.http.get("/v1/me", headers=env.h(token)).json()["roles"] == []
    commands.change_roles(
        env.engine, TENANT, email, add=["legal_reviewer"], remove=[], allow_no_governing_pair=True
    )
    assert env.http.get("/v1/me", headers=env.h(token)).json()["roles"] == ["legal_reviewer"]


def test_a_recheck_never_records_use_but_another_request_does(env: Env) -> None:
    email, _ = invite(env.engine)
    token = env.sign_in(email, subject := unique("s"))
    who = env.auth.authenticate(token)
    env.clock.advance(minutes=20)
    assert env.auth.recheck(who, token)
    env.clock.advance(minutes=15)  # 35 minutes since the last request: a stream alone is idle
    assert not env.auth.recheck(who, token)

    env.clock.offset = timedelta(0)
    token = env.sign_in(email, subject)
    who = env.auth.authenticate(token)
    env.clock.advance(minutes=20)
    assert env.http.get("/v1/me", headers=env.h(token)).status_code == 200  # another tab
    env.clock.advance(minutes=15)
    assert env.auth.recheck(who, token)


# -- open streams ----------------------------------------------------------------------------


def _stream_until_end(env: Env, token: str, run_id: str, during: Callable[[], object]) -> str:
    with env.http.stream("GET", f"/v1/runs/{run_id}/events", headers=env.h(token)) as r:
        assert r.status_code == 200
        lines = r.iter_lines()
        assert next(lines).startswith("id: ")
        during()
        return "\n".join(lines)


def _end(body: str) -> Any:
    return json.loads(body.rsplit("data: ", 1)[1])["status"]


def test_sign_out_and_disable_end_an_open_stream(env: Env) -> None:
    email, _ = invite(env.engine)
    token = env.sign_in(email, subject := unique("s"))
    run_id = env.http.post("/v1/runs", json=START, headers=env.h(token)).json()["run_id"]
    body = _stream_until_end(env, token, run_id, lambda: env.flow.sign_out(token))
    assert _end(body) == "signed_out"

    token = env.sign_in(email, subject)
    body = _stream_until_end(
        env,
        token,
        run_id,
        lambda: commands.disable(env.engine, TENANT, email, allow_no_governing_pair=True),
    )
    assert _end(body) == "signed_out"


def test_idle_expiry_ends_an_open_stream(env: Env) -> None:
    email, _ = invite(env.engine)
    token = env.sign_in(email, unique("s"))
    run_id = env.http.post("/v1/runs", json=START, headers=env.h(token)).json()["run_id"]
    body = _stream_until_end(env, token, run_id, lambda: env.clock.advance(minutes=31))
    assert _end(body) == "signed_out"


# -- services --------------------------------------------------------------------------------


def _service_user(env: Env, *, client: str = "script-a", roles: tuple[str, ...] = ()) -> str:
    subject = unique("svc")
    commands.add_service(
        env.engine,
        TENANT,
        issuer=ISSUER,
        subject=subject,
        client_id=client,
        display_name=unique("script"),
        roles=roles or ("case_manager",),
    )
    return subject


def test_a_registered_service_signs_in_with_its_token(env: Env) -> None:
    subject = _service_user(env)
    token = env.machine_token(subject)
    me = env.http.get("/v1/me", headers=env.h(token))
    assert me.status_code == 200 and me.json()["roles"] == ["case_manager"]
    run = env.http.post("/v1/runs", json=START, headers=env.h(token))
    assert run.status_code == 201
    assert env.http.get("/v1/approvals", headers=env.h(token)).status_code == 403


def test_tokens_that_are_not_a_registered_service_are_refused(env: Env) -> None:
    subject = _service_user(env)
    email, _ = invite(env.engine)
    person = unique("person")
    env.sign_in(email, person)
    for token in (
        env.machine_token(subject, client="script-b"),  # the wrong client
        env.machine_token(person),  # a person's access token for the API
        env.machine_token(unique("unknown")),  # nobody registered
        env.idp.sign(env.idp.id_claims(sub=subject)),  # an ID token as Bearer
        env.other.sign(env.other.access_claims(sub=subject, client_id="script-a")),  # no profile
        env.machine_token(subject, exp=0),  # expired
    ):
        assert env.http.get("/v1/me", headers=env.h(token)).status_code == 401


def test_a_disabled_service_is_refused(env: Env) -> None:
    subject = _service_user(env)
    token = env.machine_token(subject)
    user = env.auth.authenticate(token).user_id
    commands.disable_user(env.engine, TENANT, user, allow_no_governing_pair=True)
    assert env.http.get("/v1/me", headers=env.h(token)).status_code == 401


def test_two_services_see_only_their_own_runs(env: Env) -> None:
    a = env.machine_token(_service_user(env))
    b = env.machine_token(
        _service_user(env, client="script-b", roles=("case_manager", "admin")), client="script-b"
    )
    run_a = env.http.post("/v1/runs", json=START, headers=env.h(a)).json()["run_id"]
    assert env.http.get(f"/v1/runs/{run_a}", headers=env.h(b)).status_code == 404
    assert env.http.post(f"/v1/runs/{run_a}/cancel", headers=env.h(b)).status_code == 404
    assert env.http.get(f"/v1/runs/{run_a}/events", headers=env.h(b)).status_code == 404
    assert env.http.get("/v1/runs", headers=env.h(b)).json() == []
    assert [r["run_id"] for r in env.http.get("/v1/runs", headers=env.h(a)).json()] == [run_a]


def test_a_service_stream_stops_at_the_tokens_exp_and_on_disable(env: Env) -> None:
    subject = _service_user(env)
    token = env.machine_token(subject)
    run_id = env.http.post("/v1/runs", json=START, headers=env.h(token)).json()["run_id"]
    body = _stream_until_end(env, token, run_id, lambda: env.clock.advance(hours=2))
    assert _end(body) == "signed_out"

    env.clock.offset = timedelta(0)
    user = env.auth.authenticate(token).user_id
    body = _stream_until_end(
        env,
        token,
        run_id,
        lambda: commands.disable_user(env.engine, TENANT, user, allow_no_governing_pair=True),
    )
    assert _end(body) == "signed_out"


def test_signed_in_has_the_session_end(env: Env) -> None:
    email, _ = invite(env.engine)
    query = env.begin()
    env.answer(query, sub=unique("s"), email=email)
    signed = env.flow.finish("acme", code="c", state=query["state"], iss=ISSUER)
    assert isinstance(signed, SignedIn) and signed.linked_now
    assert signed.expires_at - env.clock() <= timedelta(hours=1)


# -- names (M36 D1) -------------------------------------------------------------------------


def stored_name(engine: Any, user_id: str) -> Any:
    with engine.connect() as conn:
        return conn.execute(
            text("SELECT display_name FROM users WHERE id = CAST(:u AS uuid)"), {"u": user_id}
        ).scalar_one()


def sign_in_with(env: Env, email: str, subject: str, **claims: Any) -> Any:
    query = env.begin()
    env.answer(query, sub=subject, email=email, **claims)
    return env.finish(query)


def test_the_name_in_the_id_token_is_stored_and_bad_ones_are_logged_without_their_value(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    email, user = invite(env.engine)
    subject = unique("s")
    caplog.set_level("INFO", logger="gawe.auth")

    r = sign_in_with(env, email, subject, name="Ann Example")
    assert r.status_code == 200
    assert stored_name(env.engine, user) == "Ann Example"
    me = env.http.get("/v1/me", headers=env.h(r.json()["session_token"])).json()
    assert (me["name"], me["email"]) == ("Ann Example", email)
    assert "ignored the name" not in caplog.text

    # Absent: kept, and nothing logged.
    assert sign_in_with(env, email, subject).status_code == 200
    assert stored_name(env.engine, user) == "Ann Example"
    assert "ignored the name" not in caplog.text

    # Invalid: kept, sign-in still succeeds, and the log has the reason but not the value.
    assert sign_in_with(env, email, subject, name="Bob‮Legal").status_code == 200
    assert stored_name(env.engine, user) == "Ann Example"
    assert "ignored the name in an ID token from provider acme: control_character" in caplog.text
    assert "Bob" not in caplog.text and "Legal" not in caplog.text
