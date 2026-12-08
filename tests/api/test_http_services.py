"""M32 S4 over HTTP, without a database: the service route list and ownership (D7), the open
stream's rechecks and end time (D2), and the auth routes answering 404 in token mode.

A stand-in authenticator maps fixed tokens to identities, so these tests exercise the app's own
checks. The real authenticator, sessions and sign-in flow are tested against Postgres in
tests/contract/test_oidc_api_postgres.py.
"""

import json
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from gawe.api.app import SERVICE_ROUTES, create_app  # noqa: E402
from gawe.api.auth import SERVICE, AuthError, Identity, TokenAuthenticator  # noqa: E402
from gawe.api.background import InlineBackground  # noqa: E402
from gawe.api.wiring import assemble, memory_stores  # noqa: E402
from gawe.llm.fake import FakeProvider  # noqa: E402
from tests.api_bundle import bundle  # noqa: E402
from tests.engine_flow import EMAIL_PLAN  # noqa: E402
from tests.helpers import signer  # noqa: E402

PEOPLE = {
    "svc-a": Identity("t1", "svc-a", frozenset({"case_manager"}), kind=SERVICE),
    # Holds admin in the database, and still gets no override (D7).
    "svc-b": Identity("t1", "svc-b", frozenset({"case_manager", "admin"}), kind=SERVICE),
    "ann": Identity("t1", "ann", frozenset({"case_manager", "admin"})),
    "bob": Identity("t1", "bob", frozenset({"legal_reviewer"})),
    "svc-x": Identity("t2", "svc-x", frozenset({"case_manager"}), kind=SERVICE),
}
START = {"objective": "Review and email counsel", "profile": "contract_review"}

# Routes anyone may call; the auth routes check their own input.
PUBLIC = {
    ("GET", "/healthz"),
    ("GET", "/v1/demo"),
    ("GET", "/v1/auth/providers"),
    ("POST", "/v1/auth/oidc/start"),
    ("POST", "/v1/auth/oidc/finish"),
    ("POST", "/v1/auth/signout"),
}
# Routes for people only. With SERVICE_ROUTES and PUBLIC this must name every route, so a new
# route fails `test_every_route_is_classified` until someone decides who may call it.
PEOPLE_ONLY = {
    ("GET", "/v1/profiles"),
    ("GET", "/v1/profile-inputs"),  # read-only document input modes for people
    ("GET", "/v1/runs/{run_id}/verification"),
    ("GET", "/v1/runs/{run_id}/steps/{step_id}/trace"),
    ("GET", "/v1/runs/{run_id}/steps/{step_id}/undo"),
    ("POST", "/v1/runs/{run_id}/steps/{step_id}/undo"),
    ("POST", "/v1/runs/{run_id}/resume"),
    ("GET", "/v1/runs/{run_id}/audit"),
    ("GET", "/v1/runs/{run_id}/audit/verify"),
    ("GET", "/v1/approvals"),
    ("POST", "/v1/approvals/{approval_id}/decision"),
    ("GET", "/v1/handoffs"),
    ("POST", "/v1/handoffs/{run_id}/{step_id}"),
    ("GET", "/v1/review-items"),
    ("POST", "/v1/review-items/{item_id}/verdict"),
    ("GET", "/v1/settings"),
    ("POST", "/v1/settings/proposals"),
    ("GET", "/v1/settings/proposals/{version}"),
    ("GET", "/v1/people"),  # M36 D5: names are for people's screens; a script gets ids
    # M33: managing people is for admins and security admins, never a script.
    ("GET", "/v1/people/members"),
    ("POST", "/v1/people/changes"),
    ("GET", "/v1/people/changes"),
    ("GET", "/v1/people/changes/{change_id}"),
}


class StandInAuth:
    rechecks_streams = True

    def __init__(self) -> None:
        self.recheck_answer: Any = True  # True, False, an exception, or "hang"
        self.rechecks = 0

    def authenticate(self, token: str | None) -> Identity:
        who = PEOPLE.get(token or "")
        if who is None:
            raise AuthError("invalid credentials")
        return who

    def recheck(self, who: Identity, token: str | None) -> bool:
        self.rechecks += 1
        answer = self.recheck_answer
        if isinstance(answer, BaseException):
            raise answer
        if answer == "hang":
            time.sleep(0.5)
            return True
        return bool(answer)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Client:
    def __init__(self, **app_kw: Any) -> None:
        b, _ = bundle()
        self.auth = StandInAuth()
        self.clock = Clock()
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
            poll_interval=0.01,
            recheck_interval=0.05,
            recheck_timeout=0.1,
            clock=self.clock,
            **app_kw,
        )
        self.http = TestClient(self.app)

    @staticmethod
    def h(who: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {who}"}

    def start(self, who: str) -> str:
        r = self.http.post("/v1/runs", json=START, headers=self.h(who))
        assert r.status_code == 201, r.text
        return str(r.json()["run_id"])

    def stream(self, who: str, run_id: str) -> str:
        with self.http.stream("GET", f"/v1/runs/{run_id}/events", headers=self.h(who)) as r:
            assert r.status_code == 200, r.read()
            return "".join(r.iter_text())


def _routes(app: Any) -> set[tuple[str, str]]:
    return {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in (route.methods or set()) - {"HEAD"}
    }


def _end_status(body: str) -> Any:
    ends = [b for b in body.split("\n\n") if b.startswith("event: end")]
    assert len(ends) == 1, body
    return json.loads(ends[0].split("data: ", 1)[1])["status"]


# -- the route list --------------------------------------------------------------------------


def test_every_route_is_classified() -> None:
    found = _routes(Client().app)
    assert found >= SERVICE_ROUTES
    assert not (PUBLIC & SERVICE_ROUTES) and not (PEOPLE_ONLY & SERVICE_ROUTES)
    assert found == PUBLIC | SERVICE_ROUTES | PEOPLE_ONLY


def test_a_service_is_refused_every_route_not_on_its_list() -> None:
    c = Client()
    for method, path in sorted(PEOPLE_ONLY):
        url = re.sub(r"\{[a-z_]+\}", "1", path)
        r = c.http.request(method, url, headers=c.h("svc-a"), json={})
        assert r.status_code == 403, (method, path, r.status_code)
        assert r.json()["error"] == {
            "code": "forbidden",
            "message": "a service can't use this route",
        }


def test_a_service_may_use_its_routes() -> None:
    c = Client()
    assert c.http.get("/v1/me", headers=c.h("svc-a")).json()["user_id"] == "svc-a"
    assert c.http.get("/v1/tools", headers=c.h("svc-a")).status_code == 200
    run_id = c.start("svc-a")
    assert c.http.get(f"/v1/runs/{run_id}", headers=c.h("svc-a")).status_code == 200
    assert [r["run_id"] for r in c.http.get("/v1/runs", headers=c.h("svc-a")).json()] == [run_id]
    assert c.http.post(f"/v1/runs/{run_id}/cancel", headers=c.h("svc-a")).status_code == 200


def test_a_service_cannot_approve_even_with_the_role() -> None:
    c = Client()
    c.start("ann")
    for who in ("svc-a", "svc-b"):
        assert c.http.get("/v1/approvals", headers=c.h(who)).status_code == 403


# -- ownership -------------------------------------------------------------------------------


def test_another_services_run_is_not_found_for_reading_cancelling_and_streaming() -> None:
    c = Client()
    mine = c.start("svc-a")
    for who in ("svc-b", "svc-x"):  # same tenant, and another tenant
        assert c.http.get(f"/v1/runs/{mine}", headers=c.h(who)).status_code == 404
        assert c.http.post(f"/v1/runs/{mine}/cancel", headers=c.h(who)).status_code == 404
        assert c.http.get(f"/v1/runs/{mine}/events", headers=c.h(who)).status_code == 404
    # svc-b holds admin and still can't cancel it; svc-a's run is untouched.
    assert c.http.get(f"/v1/runs/{mine}", headers=c.h("svc-a")).json()["status"] != "cancelled"


def test_a_persons_run_is_not_found_for_a_service() -> None:
    c = Client()
    theirs = c.start("ann")
    assert c.http.get(f"/v1/runs/{theirs}", headers=c.h("svc-a")).status_code == 404
    assert c.http.get("/v1/runs", headers=c.h("svc-a")).json() == []


def test_the_list_is_filtered_before_the_limit() -> None:
    c = Client()
    own = c.start("svc-b")
    for _ in range(3):  # newer runs by others would fill a limit applied first
        c.start("svc-a")
        c.start("ann")
    got = c.http.get("/v1/runs?limit=1", headers=c.h("svc-b")).json()
    assert [r["run_id"] for r in got] == [own]
    assert len(c.http.get("/v1/runs?limit=3", headers=c.h("svc-a")).json()) == 3


def test_people_keep_tenant_wide_reading_and_an_admin_can_cancel_a_services_run() -> None:
    c = Client()
    run_id = c.start("svc-a")
    assert c.http.get(f"/v1/runs/{run_id}", headers=c.h("bob")).status_code == 200
    assert len(c.http.get("/v1/runs", headers=c.h("bob")).json()) == 1
    assert c.http.post(f"/v1/runs/{run_id}/cancel", headers=c.h("ann")).status_code == 200


def test_the_service_check_comes_before_the_admin_override() -> None:
    from gawe.api.errors import ForbiddenError
    from gawe.api.service import ApiService

    class Run:
        acting_user_id = "svc-a"

    with pytest.raises(ForbiddenError):
        ApiService._require_owner_or_admin(PEOPLE["svc-b"], Run())  # type: ignore[arg-type]
    ApiService._require_owner_or_admin(PEOPLE["ann"], Run())  # type: ignore[arg-type]


# -- the open stream -------------------------------------------------------------------------


# The stream tests give the stream a deadline, so a broken recheck fails them instead of hanging.


def test_a_stream_ends_signed_out_when_the_recheck_fails() -> None:
    c = Client(max_stream_seconds=5)
    run_id = c.start("ann")  # waits for an approval, so the stream stays open
    c.auth.recheck_answer = False
    started = time.monotonic()
    body = c.stream("ann", run_id)
    assert _end_status(body) == "signed_out"
    assert time.monotonic() - started < 2 and c.auth.rechecks == 1


@pytest.mark.parametrize("answer", [RuntimeError("database down"), "hang"])
def test_a_stream_fails_closed_when_the_recheck_errors_or_hangs(answer: Any) -> None:
    c = Client(max_stream_seconds=5)
    run_id = c.start("ann")
    c.auth.recheck_answer = answer
    assert _end_status(c.stream("ann", run_id)) == "signed_out"


def test_a_stream_keeps_going_while_the_recheck_passes() -> None:
    c = Client(max_stream_seconds=0.4)
    run_id = c.start("ann")
    body = c.stream("ann", run_id)
    assert "event: end" not in body and "event: audit" in body  # the deadline ended it
    assert c.auth.rechecks >= 3


def test_a_stream_sends_nothing_after_the_callers_end_time() -> None:
    c = Client()
    run_id = c.start("svc-a")
    ended = Identity("t1", "svc-a", frozenset(), kind=SERVICE, ends_at=c.clock.now)
    PEOPLE["svc-ended"] = ended
    try:
        body = c.stream("svc-ended", run_id)
    finally:
        del PEOPLE["svc-ended"]
    assert "event: audit" not in body and _end_status(body) == "signed_out"


def test_a_stream_stops_when_its_end_time_passes_while_open() -> None:
    c = Client()
    run_id = c.start("ann")
    PEOPLE["ann-ending"] = Identity(
        "t1", "ann", frozenset({"admin"}), ends_at=c.clock.now + timedelta(minutes=1)
    )
    try:
        with c.http.stream("GET", f"/v1/runs/{run_id}/events", headers=c.h("ann-ending")) as r:
            lines = r.iter_lines()
            assert next(lines).startswith("id: ")  # the first batch went out
            c.clock.now += timedelta(minutes=2)
            rest = "\n".join(lines)
    finally:
        del PEOPLE["ann-ending"]
    assert '"signed_out"' in rest


# -- token mode ------------------------------------------------------------------------------


def test_token_mode_has_no_auth_routes_and_no_rechecks() -> None:
    b, _ = bundle()
    service = assemble(
        b,
        stores=memory_stores(),
        signer=signer(),
        provider=FakeProvider([]),
        background=InlineBackground(),
    )
    http = TestClient(create_app(service=service, authenticator=TokenAuthenticator({})))
    assert http.get("/v1/auth/providers").status_code == 404
    assert http.post("/v1/auth/oidc/start", json={"provider": "x"}).status_code == 404
    finish = {"provider": "x", "code": "c", "state": "s"}
    assert http.post("/v1/auth/oidc/finish", json=finish).status_code == 404
    assert http.post("/v1/auth/signout").status_code == 404
    assert TokenAuthenticator.rechecks_streams is False
