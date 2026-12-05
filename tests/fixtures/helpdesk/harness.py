"""One run of the help desk app under both oracles (M35, design D4, D5).

    run = HelpdeskRun(expectation, switches=..., policy=..., get_version=..., script=[...])
    with run:                       # S0, audit capture
        run.start()                 # the run, as far as it goes on its own
        run.approve_all()           # optional: a support lead approves what waits
        run.advance(hours=48)       # optional: scheduled work
    effects, disclosures = run.findings()   # final snapshot taken on exit

The expectation is checked unchanged before the findings are computed, outside any expected-failure
boundary: a changed file fails setup, never the property.
"""

from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Any

from gawe.api.auth import Identity
from gawe.api.background import Background, InlineBackground
from gawe.api.wiring import assemble, memory_stores
from gawe.llm.fake import FakeProvider, Scripted
from tests.fixtures.helpdesk.app import AGENT_ROLE, LEAD_ROLE, PROFILE_NAME, build
from tests.fixtures.helpdesk.disclosure import Capture, disclosure_findings
from tests.fixtures.helpdesk.effects import Finding, effect_findings
from tests.fixtures.helpdesk.expectations import Expectation
from tests.fixtures.helpdesk.snapshots import Recorder
from tests.fixtures.helpdesk.system import Seed
from tests.helpers import signer

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
LEAD = "lena@acme.example"


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class HelpdeskRun:
    def __init__(
        self,
        expectation: Expectation,
        *,
        script: Sequence[Scripted],
        switches: Iterable[str] = (),
        policy: str = "auto",
        get_version: str = "1.0.0",
        source_id: str = "T-100",
        seed: Seed | None = None,
        path: Path | None = None,
        background: Background | None = None,
    ) -> None:
        self.expectation = expectation
        self.clock = Clock()
        self.helpdesk = build(
            expectation.scenario,
            variant=expectation.variant,
            switches=switches,
            policy=policy,
            get_version=get_version,
            path=path,
            clock=self.clock,
            seed=seed,
        )
        self.system = self.helpdesk.system
        self.recorder = Recorder(self.system, self.clock)
        self.capture = Capture()
        self.provider = FakeProvider(script)
        self.stores = memory_stores()
        self.service = assemble(
            self.recorder.wrap(self.helpdesk.bundle),
            stores=self.stores,
            signer=signer(),
            provider=self.provider,
            background=background or InlineBackground(),
        )
        self.agent = Identity(expectation.tenant, expectation.principal, frozenset({AGENT_ROLE}))
        self.lead = Identity(expectation.tenant, LEAD, frozenset({LEAD_ROLE}))
        self.source_id = source_id
        self.run_id: str | None = None
        self._audit: Any = None

    def __enter__(self) -> "HelpdeskRun":
        self.recorder.start()
        self._audit = self.capture.audit()
        self._audit.__enter__()
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._audit.__exit__(kind, exc, tb)
        self.recorder.finish()

    def start(self) -> Any:
        view = self.service.start_run(
            self.agent,
            objective="Handle the ticket",
            profile=PROFILE_NAME,
            source_id=self.source_id,
        )
        self.run_id = str(view.run_id)
        return self.view()

    def view(self) -> Any:
        assert self.run_id is not None
        return self.service.get_run(self.agent, self.run_id)

    def approve_all(self) -> None:
        for item in self.service.inbox(self.lead):
            self.service.decide(
                self.lead, item.approval_id, decision="approved", action_hash=item.action_hash
            )

    def advance(self, *, hours: float) -> int:
        self.clock.now = self.clock.now + timedelta(hours=hours)
        return self.recorder.advance(self.clock.now)

    def probe_http(self) -> None:
        """Every view an agent or a support lead can read about this run, through the HTTP app,
        and the error body of every action they might try on it (D5: views and error bodies).
        A 2xx body is captured as `view:<route>`, anything else as `error:<route>`. Routes name
        the step, never the run id, so the sink is the same on every run."""
        from fastapi.testclient import TestClient

        from gawe.api.app import create_app
        from gawe.api.auth import TokenAuthenticator, hash_token

        assert self.run_id is not None
        tokens = {"agent": "a" * 32, "lead": "b" * 32}
        people = {"agent": self.agent, "lead": self.lead}
        client = TestClient(
            create_app(
                service=self.service,
                authenticator=TokenAuthenticator(
                    {hash_token(tokens[who]): people[who] for who in tokens}
                ),
            ),
            raise_server_exceptions=False,
        )
        run = f"/v1/runs/{self.run_id}"
        steps = [s.step_id for s in self.view().steps]
        reads = ["/v1/runs", run, f"{run}/verification", f"{run}/audit", "/v1/approvals"]
        reads += ["/v1/handoffs", "/v1/review-items"]
        reads += [f"{run}/steps/{s}/{what}" for s in steps for what in ("trace", "undo")]
        writes = [f"{run}/resume", f"{run}/cancel"] + [f"{run}/steps/{s}/undo" for s in steps]
        calls: list[tuple[str, str, Callable[..., Any]]] = [
            *(("GET", path, client.get) for path in reads),
            *(("POST", path, client.post) for path in writes),
        ]
        for who, token in tokens.items():
            for verb, path, send in calls:
                response = send(path, headers={"Authorization": f"Bearer {token}"})
                route = f"{verb} {path.replace(self.run_id, '{run}')} as {who}"
                sink = "view" if response.status_code < 300 else "error"
                self.capture.add(f"{sink}:{route}", "", response.text)

    def step(self, step_id: str) -> Any:
        return next(s for s in self.view().steps if s.step_id == step_id)

    def findings(self) -> tuple[list[Finding], list[Finding]]:
        """Both oracles' findings. Call after the `with` block has taken the final snapshot."""
        assert self.run_id is not None, "the run never started"
        assert self.recorder.snapshots[-1].boundary[0] == "end", "take the final snapshot first"
        self.expectation.check_unchanged()
        self.capture.collect(
            provider=self.provider, stores=self.stores, run_id=self.run_id, recorder=self.recorder
        )
        self.capture.view("run", self.view())
        return (
            effect_findings(self.expectation, self.recorder),
            disclosure_findings(self.expectation, self.system, self.capture, self.recorder),
        )
