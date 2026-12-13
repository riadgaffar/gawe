"""`TemporalApp`: one GAWE process for a scenario, driven over HTTP (design D1).

Built the way `tests/contract/test_oidc_api_postgres.py` builds its app, with Postgres stores
instead of memory ones: `create_app` with `OidcAuthenticator`, `DatabaseRoleResolver` and a real
`SessionStore`, a test issuer for sign-in, and `assemble` with the test-owned runner and the
scenario's clock. Every human action goes over HTTP with that person's session token.

`restart()` stops this process completely (`TestRunner.stop`), then builds a new one on the same
database and mock files and calls `recover_interrupted()`, as `main.py` does at startup. The new
runner is held through recovery, so `process.started` precedes everything the new process does.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi.testclient import TestClient

from gawe.api.app import create_app
from gawe.api.service import ApiService
from gawe.api.wiring import AppBundle, assemble, postgres_stores
from gawe.auth.authenticator import OidcAuthenticator
from gawe.auth.flow import SignInFlow
from gawe.auth.providers import connect, parse_providers
from gawe.auth.roles import DatabaseRoleResolver
from gawe.auth.sessions import SessionPolicy, SessionStore
from gawe.db.people_store import PostgresPeople
from gawe.llm.fake import FakeProvider
from tests.fixtures.temporal.barrier import BarrierRegistry
from tests.fixtures.temporal.people import Tenant
from tests.fixtures.temporal.record import CausalRecord
from tests.fixtures.temporal.runner import TestRunner
from tests.helpers import signer
from tests.oidc_issuer import CLIENT_ID, ISSUER, TestIssuer

if TYPE_CHECKING:
    import pytest

    from tests.fixtures.temporal.barriers import Points
    from tests.fixtures.temporal.instrument import Instrument
    from tests.fixtures.temporal.oracle import ToolClass

SECRET = "client-secret-temporal"
REDIRECT = "https://gawe.example.test/auth/callback/acme"


class ScriptedModel(FakeProvider):
    """The scripted model, with answers added as a scenario goes (a run's plan before it
    starts, a restarted process's remaining answers)."""

    def add(self, answers: list[Any]) -> None:
        self._script.extend(answers)


class Clock:
    """Real time plus an offset, so ID tokens signed now still check against it."""

    def __init__(self) -> None:
        self.offset = timedelta(0)

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset

    def advance(self, **kw: float) -> None:
        self.offset += timedelta(**kw)


@dataclass
class Scenario:
    """What survives a restart: the database, the mock files, the tenant, the clock, the issuer,
    the barriers and the causal record."""

    engine: Any
    tenant: Tenant
    data_dir: Path
    make_bundle: Callable[[Path], AppBundle]
    clock: Clock = field(default_factory=Clock)
    issuer: TestIssuer = field(default_factory=TestIssuer)
    barriers: BarrierRegistry = field(default_factory=BarrierRegistry)
    record: CausalRecord = field(default_factory=CausalRecord)
    instrument: "Instrument | None" = None
    current: "TemporalApp | None" = None  # the running process, for a failure's evidence

    def instrumented(self, monkeypatch: "pytest.MonkeyPatch") -> "Points":
        """Turn on the causal record's server-side entries and the boundary barriers for this
        scenario (design D2, D4); returns where barriers are armed."""
        from tests.fixtures.temporal import cancel
        from tests.fixtures.temporal.barriers import Points
        from tests.fixtures.temporal.instrument import Instrument

        if self.instrument is None:
            self.instrument = Instrument(self.record, Points(self.barriers))
            self.instrument.install(monkeypatch)
            cancel.install(monkeypatch, self.record)
        return self.instrument.points


class TemporalApp:
    def __init__(self, scenario: Scenario, model: list[Any], *, held: bool = False) -> None:
        self.scenario = scenario
        s = scenario
        s.current = self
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
                        "tenant_id": s.tenant.id,
                    }
                ]
            },
            {"ACME_SECRET": SECRET},
        )
        client = httpx.Client(transport=s.issuer.transport())
        providers = connect(configs, client)
        self.sessions = SessionStore(s.engine, SessionPolicy(), s.clock)
        flow = SignInFlow(s.engine, providers, self.sessions, client)
        auth = OidcAuthenticator(s.engine, self.sessions, providers, DatabaseRoleResolver(s.engine))
        self.runner = TestRunner(s.barriers, held=held)
        self.model = ScriptedModel(model)
        bundle = s.make_bundle(s.data_dir)
        self.stores = postgres_stores(s.engine, people=True)
        if s.instrument is not None:
            bundle, self.stores = s.instrument.bundle(bundle), s.instrument.stores(self.stores)
        self.bundle = bundle
        self.service: ApiService = assemble(
            bundle,
            stores=self.stores,
            signer=signer(),
            provider=self.model,
            background=self.runner,
            clock=s.clock,
        )
        self.app = create_app(
            service=self.service,
            authenticator=auth,
            sign_in=flow,
            clock=s.clock,
            people=PostgresPeople(s.engine),
        )
        self.http = TestClient(self.app)

    @property
    def effects(self) -> dict[str, "ToolClass"]:
        """Each tool's effect class in this process (D4), as wiring keeps undo: not for a
        prepare-only write."""
        from tests.fixtures.temporal.oracle import effect_classes

        b = self.bundle
        return effect_classes(b.manifests, [k for k in b.undoable if k not in b.prepare_only])

    # -- sign-in ------------------------------------------------------------------------

    def sign_in(self, name: str) -> str:
        """Signs a cast member in through the test issuer; keeps and returns their token."""
        t = self.scenario.tenant
        r = self.http.post("/v1/auth/oidc/start", json={"provider": "acme"})
        assert r.status_code == 200, r.text
        query = {
            k: v[0] for k, v in parse_qs(urlsplit(r.json()["authorization_url"]).query).items()
        }
        issuer = self.scenario.issuer

        def handle(request: httpx.Request) -> httpx.Response:
            token = issuer.sign(
                issuer.id_claims(nonce=query["nonce"], sub=f"sub-{name}", email=t.email(name))
            )
            return httpx.Response(200, json={"id_token": token, "token_type": "Bearer"})

        issuer.token_handler = handle
        r = self.http.post(
            "/v1/auth/oidc/finish",
            json={"provider": "acme", "code": "code-1", "state": query["state"], "iss": ISSUER},
        )
        assert r.status_code == 200, r.text
        token = str(r.json()["session_token"])
        t.tokens[name] = token
        return token

    def sign_in_all(self, names: Mapping[str, Any] | None = None) -> None:
        for name in names if names is not None else self.scenario.tenant.ids:
            self.sign_in(name)

    # -- requests as a person -----------------------------------------------------------

    def _h(self, name: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.scenario.tenant.tokens[name]}"}

    def get(self, name: str, path: str) -> Any:
        return self.http.get(path, headers=self._h(name))

    def post(self, name: str, path: str, body: Mapping[str, Any] | None = None) -> Any:
        return self.http.post(path, json=dict(body or {}), headers=self._h(name))

    def start_run(self, name: str, document: str | None, objective: str = "Review it") -> str:
        body: dict[str, Any] = {"objective": objective, "profile": "contract_review"}
        if document is not None:
            body["document"] = document
        r = self.post(name, "/v1/runs", body)
        assert r.status_code == 201, r.text
        return str(r.json()["run_id"])

    def run(self, name: str, run_id: str) -> dict[str, Any]:
        r = self.get(name, f"/v1/runs/{run_id}")
        assert r.status_code == 200, r.text
        return dict(r.json())

    def inbox(self, name: str) -> list[dict[str, Any]]:
        r = self.get(name, "/v1/approvals")
        assert r.status_code == 200, r.text
        return list(r.json())

    def decide(self, name: str, item: Mapping[str, Any], decision: str = "approved") -> Any:
        return self.post(
            name,
            f"/v1/approvals/{item['approval_id']}/decision",
            {"decision": decision, "action_hash": item["action_hash"]},
        )

    # -- the process --------------------------------------------------------------------

    def settle(self, timeout: float = 10.0) -> None:
        """Wait for every background job this process started."""
        self.runner.wait_idle(timeout)

    def restart(self, model: list[Any] | None = None, *, held: bool = False) -> "TemporalApp":
        """Stop this process completely, then start a new one on the same database and run
        recovery. Sessions live in the database, so signed-in people stay signed in."""
        held_at = self.runner.stop()
        alive = self.runner.alive
        self.http.close()
        self.scenario.record.append(
            "process.stopped", dropped=self.runner.dropped, held_at=held_at, alive=alive
        )
        # Recovery hands each run to the runner; hold it, so nothing the new process does is
        # recorded before `process.started`. Then let recovery's work go, unless the caller
        # wants the new process held.
        new = TemporalApp(self.scenario, model if model is not None else [], held=True)
        resumed = new.service.recover_interrupted()
        self.scenario.record.append(
            "process.started", resumed=list(resumed), queued=new.runner.queued
        )
        if not held:
            new.runner.held = False
            new.runner.release()
        return new

    def close(self) -> None:
        self.runner.stop()
        self.http.close()
