"""The HTTP layer: FastAPI routes that translate requests into ApiService calls.

There is no business logic here. Authentication happens in one dependency, errors are converted to
a uniform `{"error": {"code", "message"}}` body, and validation errors never echo the request
body (it may hold a confidential document).

Endpoints (all under /v1 except /healthz; every one needs `Authorization: Bearer <token>`
except /healthz, /v1/demo and the first three auth routes):

    GET  /healthz                         liveness, no auth
    GET  /v1/auth/providers               OIDC mode: the providers to sign in with (M32)
    POST /v1/auth/oidc/start              OIDC mode: begin a sign-in at one provider
    POST /v1/auth/oidc/finish             OIDC mode: finish it; answers a GAWE session token
    POST /v1/auth/signout                 OIDC mode: end the caller's GAWE session
    GET  /v1/tools                        registered tools and their input schemas
    POST /v1/runs                         start a run (planning continues in the background)
    GET  /v1/runs                         the tenant's runs, newest first
    GET  /v1/runs/{id}                    one run with its steps and policy outcomes
    POST /v1/runs/{id}/cancel             cancel (owner or admin)
    POST /v1/runs/{id}/resume             drive the run again, e.g. after a restart (owner/admin)
    GET  /v1/runs/{id}/audit              the run's audit events
    GET  /v1/runs/{id}/audit/verify       check the hash chain and its anchor
    GET  /v1/runs/{id}/events             server-sent events: audit events as they happen
    GET  /v1/approvals                    open approvals the caller could decide
    POST /v1/approvals/{id}/decision      approve or reject, echoing the action hash shown
    GET  /v1/handoffs                     prepared actions the caller could mark (M20)
    POST /v1/handoffs/{run}/{step}        mark one done (optional reference) or not done

The auth routes answer 404 in token mode. In OIDC mode a service (a script with a provider
token) may call only `SERVICE_ROUTES`, and sees only runs it started (design D7).
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from fastapi import Depends, FastAPI, Header, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from gawe.api.auth import Authenticator, AuthError, Identity, parse_bearer
from gawe.api.errors import (
    ApiError,
    BadRequestError,
    ForbiddenError,
    NotFoundError,
    SignInRefusedError,
    TooManyRequestsError,
    UnauthorizedError,
)
from gawe.api.people import MAX_LOOKUP, NoPeople, People
from gawe.api.schemas import (
    ApprovalView,
    AuditEventView,
    AuditVerificationView,
    HandoffView,
    MemberView,
    MeView,
    PeopleChangeView,
    PeopleProposalView,
    PersonView,
    ProposalView,
    ReviewItemView,
    RunView,
    SettingsView,
    StepTraceView,
    ToolView,
    VerificationView,
)
from gawe.api.service import ApiService
from gawe.api.throttle import FailureThrottle
from gawe.auth.people_changes import ChangeRequest
from gawe.core.audit import AnchorPoint
from gawe.llm.planner import MAX_OBJECTIVE_CHARS
from gawe.maintenance.schedule import PeriodicTicker

if TYPE_CHECKING:
    from gawe.auth.flow import SignInFlow

log = logging.getLogger("gawe.api")

DEFAULT_MAX_BODY_BYTES = 1_500_000
_SHA256 = r"^[0-9a-f]{64}$"

# M32 (D7): the only routes a service may call. Every other route refuses a service with 403,
# so a new route stays closed to scripts until it is added here.
SERVICE_ROUTES = frozenset(
    {
        ("GET", "/v1/me"),
        ("GET", "/v1/tools"),
        ("POST", "/v1/runs"),
        ("GET", "/v1/runs"),
        ("GET", "/v1/runs/{run_id}"),
        ("POST", "/v1/runs/{run_id}/cancel"),
        ("GET", "/v1/runs/{run_id}/events"),
    }
)
_SIGNED_OUT = f"event: end\ndata: {json.dumps({'status': 'signed_out'})}\n\n"


def _utc_now() -> datetime:
    return datetime.now(UTC)


class StartRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str = Field(min_length=1, max_length=MAX_OBJECTIVE_CHARS)
    profile: str = Field(min_length=1, max_length=64)
    document: str | None = None  # length is limited by the service and the body-size cap
    source_id: str | None = Field(default=None, max_length=64)  # format checked by the service
    # M29: honest or fooled, for the scripted demo model only; refused under a real model.
    model_mode: Literal["honest", "fooled"] | None = None


class ProposalBody(BaseModel):
    """M30: new values for one app's settings, all of them (the schema says which)."""

    model_config = ConfigDict(extra="forbid")
    app: str = Field(min_length=1, max_length=64)
    settings: dict[str, Any]


class PeopleChangeBody(BaseModel):
    """M33 D8: an invite names an email; every other change names the person by `user_id`. The
    service checks which fields belong to the kind (`bad_request`)."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["invite", "roles", "disable", "enable"]
    email: str | None = Field(default=None, max_length=320)
    user_id: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    add: list[str] = Field(default_factory=list, max_length=32)
    remove: list[str] = Field(default_factory=list, max_length=32)


class DecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["approved", "rejected"]
    action_hash: str = Field(pattern=_SHA256)
    comment: str | None = Field(default=None, max_length=2000)


class HandoffBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["done", "not_done"]
    action_hash: str = Field(pattern=_SHA256)
    reference: str | None = Field(default=None, max_length=120)


class SignInStartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=64)


class SignInFinishBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=64)
    code: str = Field(min_length=1, max_length=4096)
    state: str = Field(min_length=1, max_length=512)
    iss: str | None = Field(default=None, min_length=1, max_length=2048)


class VerdictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["confirmed", "missed_risk"]


def create_app(
    *,
    service: ApiService,
    authenticator: Authenticator,
    sign_in: "SignInFlow | None" = None,
    cors_origins: Sequence[str] = (),
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    poll_interval: float = 1.0,
    heartbeat_interval: float = 15.0,
    max_stream_seconds: float = 3600.0,
    throttle: FailureThrottle | None = None,
    maintenance_interval: float | None = None,
    demo: Mapping[str, Any] | None = None,
    recheck_interval: float = 5.0,
    recheck_timeout: float = 2.0,
    clock: Callable[[], datetime] = _utc_now,
    people: People | None = None,
) -> FastAPI:
    """With `maintenance_interval`, the service's maintenance runner ticks on that schedule
    for the app's lifetime (first tick at startup), independent of requests. `demo` (M29) is
    what `GET /v1/demo` answers; without it, that route is not found.

    M32: `sign_in` (OIDC mode) serves the auth routes, which are not found without it. When the
    authenticator rechecks streams, an open stream checks its caller every `recheck_interval`
    seconds and ends with `signed_out` when that fails, errors or takes over `recheck_timeout`;
    before each batch it compares `clock()` with the caller's end time.

    M36: `people` answers `GET /v1/people` and the names on `GET /v1/me`. Without it, nobody is
    known and the UI shows user ids."""
    directory: People = people if people is not None else NoPeople()
    failures = throttle if throttle is not None else FailureThrottle()
    runner = service.maintenance_runner
    if maintenance_interval is not None and runner is None:
        raise ValueError("a maintenance interval needs a service with a maintenance runner")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        ticker = None
        if maintenance_interval is not None and runner is not None:
            ticker = PeriodicTicker(runner.tick, interval=maintenance_interval)
            ticker.start()
        app.state.maintenance_ticker = ticker
        try:
            yield
        finally:
            if ticker is not None:
                await ticker.stop()

    app = FastAPI(title="GAWE", version="0.1.0", lifespan=lifespan)

    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cors_origins),  # explicit origins only, never "*"
            allow_credentials=False,  # bearer tokens travel in a header, not cookies
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type", "Last-Event-ID"],
        )

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > max_body_bytes):
            return _error(413, "payload_too_large", "request body is too large")
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(ApiError)
    async def api_error(request: Request, exc: ApiError) -> JSONResponse:
        headers: dict[str, str] | None = None
        if exc.status == 401:
            headers = {"WWW-Authenticate": "Bearer"}
        elif isinstance(exc, TooManyRequestsError):
            headers = {"Retry-After": str(exc.retry_after)}
        extra = None
        if isinstance(exc, SignInRefusedError) and exc.signout_url:
            extra = {"signout_url": exc.signout_url}
        return _error(exc.status, exc.code, exc.message, headers, exc.details, extra)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Only where and why; never the submitted values.
        details = [{"loc": [str(p) for p in e["loc"]], "msg": e["msg"]} for e in exc.errors()]
        body = {
            "error": {"code": "validation_error", "message": "invalid request", "details": details}
        }
        return JSONResponse(body, status_code=422)

    def identity(request: Request, authorization: str | None = Header(default=None)) -> Identity:
        client = request.client.host if request.client else "unknown"
        wait = failures.retry_after(client)
        if wait is not None:
            raise TooManyRequestsError("too many failed attempts; try again later", wait)
        try:
            who = authenticator.authenticate(parse_bearer(authorization))
        except AuthError:
            failures.record_failure(client)
            raise UnauthorizedError("invalid credentials") from None
        if who.is_service:
            route = request.scope.get("route")
            if (request.method, getattr(route, "path", None)) not in SERVICE_ROUTES:
                raise ForbiddenError("a service can't use this route")
        return who

    def oidc() -> "SignInFlow":
        if sign_in is None:  # token mode
            raise NotFoundError("not found")
        return sign_in

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/demo")
    def demo_view() -> Mapping[str, Any]:
        # M29: no sign-in needed, because the demo's sign-in page lists its people from it. Only
        # an API started with the scripted demo model has it; it holds no token.
        if demo is None:
            raise NotFoundError("not found")
        return demo

    @app.get("/v1/auth/providers")
    def auth_providers() -> list[dict[str, str | None]]:
        return oidc().provider_views()

    @app.post("/v1/auth/oidc/start")
    def oidc_start(body: SignInStartBody) -> dict[str, str]:
        from gawe.auth.flow import SignInFailed

        try:
            started = oidc().start(body.provider)
        except SignInFailed:
            raise NotFoundError("provider not found") from None
        return {
            "authorization_url": started.authorization_url,
            "state": started.state,
            "expires_at": started.expires_at.isoformat(),
        }

    @app.post("/v1/auth/oidc/finish")
    def oidc_finish(body: SignInFinishBody, request: Request) -> dict[str, str]:
        from gawe.auth.flow import SignInFailed

        flow = oidc()
        client = request.client.host if request.client else "unknown"
        wait = failures.retry_after(client)
        if wait is not None:
            raise TooManyRequestsError("too many failed attempts; try again later", wait)
        try:
            signed = flow.finish(body.provider, code=body.code, state=body.state, iss=body.iss)
        except SignInFailed as exc:
            failures.record_failure(client)
            raise SignInRefusedError("sign-in refused", exc.signout_url) from None
        return {"session_token": signed.session_token, "expires_at": signed.expires_at.isoformat()}

    @app.post("/v1/auth/signout", status_code=204)
    def signout(authorization: str | None = Header(default=None)) -> Response:
        # Always 204: whether a session was open is not revealed.
        oidc().sign_out(parse_bearer(authorization))
        return Response(status_code=204)

    @app.get("/v1/me")
    def me(who: Identity = Depends(identity)) -> MeView:
        found = directory.lookup(who.tenant_id, [who.user_id])
        return MeView(
            user_id=who.user_id,
            tenant_id=who.tenant_id,
            roles=tuple(sorted(who.roles)),
            name=found[0].name if found else None,
            email=found[0].email if found else None,
        )

    @app.get("/v1/people")
    def people_lookup(
        id: list[str] = Query(default=[]),  # noqa: A002 - the query parameter's name
        who: Identity = Depends(identity),
    ) -> list[PersonView]:
        # M36 D5: people only (not in SERVICE_ROUTES); the caller's tenant is the boundary.
        if len(id) > MAX_LOOKUP:
            raise BadRequestError(f"at most {MAX_LOOKUP} ids at a time")
        return [
            PersonView(user_id=p.user_id, kind=p.kind, name=p.name, email=p.email)
            for p in directory.lookup(who.tenant_id, id)
        ]

    @app.get("/v1/tools")
    def tools(who: Identity = Depends(identity)) -> list[ToolView]:
        return service.list_tools(who)

    @app.get("/v1/profiles")
    def profiles(who: Identity = Depends(identity)) -> list[str]:
        return service.list_profiles(who)

    @app.get("/v1/profile-inputs")
    def profile_inputs(who: Identity = Depends(identity)) -> dict[str, str]:
        return service.profile_inputs(who)

    @app.post("/v1/runs", status_code=201)
    def start_run(body: StartRunBody, who: Identity = Depends(identity)) -> RunView:
        return service.start_run(
            who,
            objective=body.objective,
            profile=body.profile,
            document=body.document,
            source_id=body.source_id,
            model_mode=body.model_mode,
        )

    @app.get("/v1/runs")
    def list_runs(
        limit: int = Query(default=50, ge=1, le=100), who: Identity = Depends(identity)
    ) -> list[RunView]:
        return service.list_runs(who, limit=limit)

    @app.get("/v1/runs/{run_id}")
    def get_run(run_id: str, who: Identity = Depends(identity)) -> RunView:
        return service.get_run(who, run_id)

    @app.post("/v1/runs/{run_id}/steps/{step_id}/undo", status_code=201)
    def undo(run_id: str, step_id: str, who: Identity = Depends(identity)) -> RunView:
        return service.request_undo(who, run_id, step_id)

    @app.get("/v1/runs/{run_id}/steps/{step_id}/undo")
    def undo_view(run_id: str, step_id: str, who: Identity = Depends(identity)) -> dict[str, Any]:
        return service.undo_view(who, run_id, step_id)

    @app.get("/v1/runs/{run_id}/verification")
    def verification_evidence(
        run_id: str, who: Identity = Depends(identity)
    ) -> list[VerificationView]:
        return service.verification_evidence(who, run_id)

    @app.get("/v1/runs/{run_id}/steps/{step_id}/trace")
    def step_trace(run_id: str, step_id: str, who: Identity = Depends(identity)) -> StepTraceView:
        return service.step_trace(who, run_id, step_id)

    @app.post("/v1/runs/{run_id}/cancel")
    def cancel_run(run_id: str, who: Identity = Depends(identity)) -> RunView:
        return service.cancel_run(who, run_id)

    @app.post("/v1/runs/{run_id}/resume", status_code=202)
    def resume_run(run_id: str, who: Identity = Depends(identity)) -> RunView:
        return service.resume_run(who, run_id)

    @app.get("/v1/runs/{run_id}/audit")
    def audit(run_id: str, who: Identity = Depends(identity)) -> list[AuditEventView]:
        return service.audit_events(who, run_id)

    @app.get("/v1/runs/{run_id}/audit/verify")
    def verify(
        run_id: str,
        anchor_seq: int | None = Query(default=None, ge=1),
        anchor_head: str | None = Query(default=None, pattern=_SHA256),
        who: Identity = Depends(identity),
    ) -> AuditVerificationView:
        if (anchor_seq is None) != (anchor_head is None):
            raise BadRequestError("anchor_seq and anchor_head must be given together")
        anchor = (
            AnchorPoint(seq=anchor_seq, head=anchor_head)
            if anchor_seq is not None and anchor_head is not None
            else None
        )
        return service.verify_audit(who, run_id, anchor=anchor)

    @app.get("/v1/settings", response_model_by_alias=True)
    def settings(who: Identity = Depends(identity)) -> SettingsView:
        return service.settings_view(who)

    @app.post("/v1/settings/proposals", status_code=201)
    def propose(body: ProposalBody, who: Identity = Depends(identity)) -> ProposalView:
        return service.propose(who, body.app, body.settings)

    @app.get("/v1/settings/proposals/{version}")
    def proposal(version: int, who: Identity = Depends(identity)) -> ProposalView:
        return service.settings_proposal(who, version)

    @app.get("/v1/people/members")
    def people_members(who: Identity = Depends(identity)) -> list[MemberView]:
        return service.people_members(who)

    @app.post("/v1/people/changes", status_code=201)
    def propose_people_change(
        body: PeopleChangeBody, response: Response, who: Identity = Depends(identity)
    ) -> PeopleProposalView:
        proposed = service.propose_people(
            who,
            ChangeRequest(
                kind=body.kind,
                subject=body.user_id,
                email=body.email,
                display_name=body.name,
                add=tuple(body.add),
                remove=tuple(body.remove),
            ),
        )
        if proposed.run is None:
            response.status_code = 202  # applied at once: nothing waits
        return proposed

    @app.get("/v1/people/changes")
    def people_changes(
        subject: str | None = Query(default=None, max_length=64),
        state: str | None = Query(default=None, max_length=32),
        limit: int = Query(default=50, ge=1, le=100),
        who: Identity = Depends(identity),
    ) -> list[PeopleChangeView]:
        return service.people_changes(who, subject=subject, state=state, limit=limit)

    @app.get("/v1/people/changes/{change_id}")
    def people_change(change_id: str, who: Identity = Depends(identity)) -> PeopleChangeView:
        return service.people_change(who, change_id)

    @app.get("/v1/approvals")
    def inbox(who: Identity = Depends(identity)) -> list[ApprovalView]:
        return service.inbox(who)

    @app.post("/v1/approvals/{approval_id}/decision")
    def decide(
        approval_id: str, body: DecisionBody, who: Identity = Depends(identity)
    ) -> ApprovalView:
        return service.decide(
            who,
            approval_id,
            decision=body.decision,
            action_hash=body.action_hash,
            comment=body.comment,
        )

    @app.get("/v1/handoffs")
    def handoffs(who: Identity = Depends(identity)) -> list[HandoffView]:
        return service.handoffs(who)

    @app.post("/v1/handoffs/{run_id}/{step_id}")
    def mark_handoff(
        run_id: str, step_id: str, body: HandoffBody, who: Identity = Depends(identity)
    ) -> HandoffView:
        return service.mark_handoff(
            who,
            run_id,
            step_id,
            done=body.outcome == "done",
            action_hash=body.action_hash,
            reference=body.reference,
        )

    @app.get("/v1/review-items")
    def review_items(
        status: Literal["open", "confirmed", "missed_risk", "all"] = Query(default="open"),
        who: Identity = Depends(identity),
    ) -> list[ReviewItemView]:
        return service.review_items(who, status=None if status == "all" else status)

    @app.post("/v1/review-items/{item_id}/verdict")
    def review_verdict(
        item_id: str, body: VerdictBody, who: Identity = Depends(identity)
    ) -> ReviewItemView:
        return service.review_verdict(who, item_id, verdict=body.verdict)

    @app.get("/v1/runs/{run_id}/events")
    async def events(
        run_id: str,
        request: Request,
        after: int = Query(default=0, ge=0),
        last_event_id: str | None = Header(default=None),
        who: Identity = Depends(identity),
    ) -> StreamingResponse:
        start = after
        if last_event_id is not None and last_event_id.isdigit():
            start = max(start, int(last_event_id))
        # The first page is fetched before streaming starts so a bad id or tenant gets a 404.
        first = await run_in_threadpool(service.events_after, who, run_id, after_seq=start)
        token = parse_bearer(request.headers.get("authorization"))

        def ended() -> bool:
            return who.ends_at is not None and clock() >= who.ends_at

        async def still_allowed() -> bool:
            # M32 (D2): fails closed; an error or a slow answer ends the stream.
            try:
                return bool(
                    await asyncio.wait_for(
                        run_in_threadpool(authenticator.recheck, who, token),
                        timeout=recheck_timeout,
                    )
                )
            except Exception:  # noqa: BLE001 - any failure ends the stream
                log.warning("an open stream's recheck failed; ending it")
                return False

        async def stream() -> AsyncIterator[str]:
            page, seq = first, start
            deadline = time.monotonic() + max_stream_seconds
            quiet_since = time.monotonic()
            next_check = time.monotonic() + recheck_interval
            while True:
                if ended():
                    yield _SIGNED_OUT
                    return
                for event in page.events:
                    seq = event.seq
                    quiet_since = time.monotonic()
                    yield f"id: {event.seq}\nevent: audit\ndata: {event.model_dump_json()}\n\n"
                if page.finished:
                    yield f"event: end\ndata: {json.dumps({'status': page.run_status})}\n\n"
                    return
                if await request.is_disconnected() or time.monotonic() > deadline:
                    return
                if time.monotonic() - quiet_since >= heartbeat_interval:
                    quiet_since = time.monotonic()
                    yield ": keepalive\n\n"
                await asyncio.sleep(poll_interval)
                if authenticator.rechecks_streams and time.monotonic() >= next_check:
                    next_check = time.monotonic() + recheck_interval
                    if not await still_allowed():
                        yield _SIGNED_OUT
                        return
                try:
                    page = await run_in_threadpool(service.events_after, who, run_id, after_seq=seq)
                except ApiError:
                    return

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


def _error(
    status: int,
    code: str,
    message: str,
    headers: dict[str, str] | None = None,
    details: list[dict[str, str]] | None = None,
    extra: dict[str, str] | None = None,
) -> JSONResponse:
    error: dict[str, Any] = {"code": code, "message": message}
    if details:
        error["details"] = details
    if extra:
        error |= extra
    return JSONResponse({"error": error}, status_code=status, headers=headers)
