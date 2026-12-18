"""Process entry point: reads the environment and builds the ASGI app.

    uvicorn --factory gawe.api.main:create_app_from_env

Required: GAWE_APP (module:function returning an AppBundle), GAWE_POLICY_SIGNING_KEY,
GAWE_API_TOKENS_FILE, and ANTHROPIC_API_KEY + GAWE_LLM_MODEL for the LLM.
Optional: GAWE_LLM_PROVIDER=anthropic|demo (default anthropic; `demo` is the scripted demo model,
no key needed, M29), GAWE_TENANT_SETTINGS (per-tenant app settings, M29),
GAWE_CLM=mock|salesforce (contract review's contract system, default mock; salesforce needs
GAWE_SF_INSTANCE_URL, GAWE_SF_CLIENT_ID and GAWE_SF_CLIENT_SECRET, a Developer Edition or
sandbox org only; see docs/salesforce.md, M31),
GAWE_STORE=memory|postgres (default postgres, see gawe.db.session for the database
variables), GAWE_CORS_ORIGINS (comma-separated), GAWE_WORKERS (default 4),
GAWE_APP_DB_PASSWORD (connect as the limited gawe_app role; see `make app-role`),
GAWE_AUTO_RESUME=0 (do not restart unfinished runs at startup; default on),
GAWE_AUTH_FAIL_LIMIT (default 20) and GAWE_AUTH_FAIL_WINDOW_SECONDS (default 300),
GAWE_ANCHOR_SINKS and GAWE_ANCHOR_DIR (anchor each finished run's audit head; see
gawe.anchoring.config; off by default).
Maintenance: GAWE_MAINTENANCE_INTERVAL_SECONDS (default 30, 1-300) runs the verification sweep
inside this process; GAWE_VERIFICATION_DEADLINE_SECONDS (default 300, 30-3600, longer than the
interval) sets the read-back deadline; GAWE_MAINTENANCE_BATCH_SIZE (default 50) and
GAWE_MAINTENANCE_MAX_JOBS (default 500) bound one tick. See gawe.maintenance.settings.

Sign-in (M32): GAWE_AUTH=tokens|oidc, one per deployment (default tokens). Token mode needs
GAWE_API_TOKENS_FILE. OIDC mode needs GAWE_STORE=postgres and GAWE_OIDC_PROVIDERS (the provider
file, see gawe.auth.providers, whose client secrets come from the variables it names); optional
GAWE_SESSION_SECONDS (default 3600) and GAWE_SESSION_IDLE_SECONDS (default 1800).

With GAWE_STORE=memory nothing survives a restart; it is for local demos only.
"""

import importlib
import logging
import os
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

from gawe.anchoring.config import AnchorConfigError, sinks_from_env
from gawe.api.auth import TokenAuthenticator
from gawe.api.background import ThreadBackground
from gawe.api.people import People
from gawe.api.throttle import DEFAULT_LIMIT, DEFAULT_WINDOW_SECONDS, FailureThrottle
from gawe.api.wiring import AppBundle, Stores, assemble, memory_stores, postgres_stores
from gawe.core.policy.signing import PolicySigner
from gawe.core.review import ReviewKey
from gawe.maintenance.settings import MaintenanceSettings, SettingsError

log = logging.getLogger("gawe.api")


class ConfigError(RuntimeError):
    """A required setting is missing or invalid."""


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer") from exc
    if value < 1:
        raise ConfigError(f"{name} must be at least 1")
    return value


def _load_bundle(spec: str) -> AppBundle:
    module_name, sep, function = spec.partition(":")
    if not sep or not module_name or not function:
        raise ConfigError("GAWE_APP must look like 'package.module:function'")
    bundle = getattr(importlib.import_module(module_name), function)()
    if not isinstance(bundle, AppBundle):
        raise ConfigError("GAWE_APP must return an AppBundle")
    return bundle


def review_key_from_env() -> ReviewKey | None:
    try:
        key = ReviewKey.from_env()
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    if key is None:
        log.warning(
            "the next-day review runs without its sample; set GAWE_REVIEW_SAMPLE_KEY "
            "(at least 32 random bytes, hex, not the signing key) to turn it on"
        )
    return key


def _provider_from_env() -> Any:
    """`GAWE_LLM_PROVIDER`: `anthropic` (the default) or `demo`, the scripted demo model (M29),
    which needs no key and answers only the demo's scenes."""
    kind = os.environ.get("GAWE_LLM_PROVIDER", "anthropic").strip().lower()
    if kind == "demo":
        from gawe.demo.model import DemoModel

        log.warning("the API is running the scripted demo model, not a real one")
        return DemoModel()
    if kind != "anthropic":
        raise ConfigError("GAWE_LLM_PROVIDER must be 'anthropic' or 'demo'")
    from gawe.llm.anthropic_provider import AnthropicProvider

    return AnthropicProvider()


def _oidc_from_env(engine: Any) -> tuple[Any, Any]:
    """OIDC mode's authenticator and sign-in flow. Reads the provider file, checks each
    provider's discovery document, and checks every provider's tenant exists."""
    import httpx
    from sqlalchemy import text

    from gawe.auth.authenticator import OidcAuthenticator
    from gawe.auth.flow import SignInFlow
    from gawe.auth.oidc.errors import ProviderError
    from gawe.auth.providers import connect, load_providers
    from gawe.auth.roles import DatabaseRoleResolver
    from gawe.auth.sessions import SessionPolicy, SessionStore

    try:
        policy = SessionPolicy(
            absolute=timedelta(seconds=_int_env("GAWE_SESSION_SECONDS", 3600)),
            idle=timedelta(seconds=_int_env("GAWE_SESSION_IDLE_SECONDS", 1800)),
        )
    except ValueError as exc:
        raise ConfigError(f"session settings: {exc}") from exc
    client = httpx.Client()
    try:
        providers = connect(load_providers(Path(_required("GAWE_OIDC_PROVIDERS"))), client)
    except ProviderError as exc:
        raise ConfigError(str(exc)) from exc
    with engine.connect() as conn:
        for p in providers.values():
            found = conn.execute(
                text("SELECT 1 FROM tenants WHERE id = CAST(:t AS uuid)"),
                {"t": p.config.tenant_id},
            ).first()
            if found is None:
                raise ConfigError(f"provider {p.config.name!r}: its tenant doesn't exist")
    sessions = SessionStore(engine, policy)
    authenticator = OidcAuthenticator(engine, sessions, providers, DatabaseRoleResolver(engine))
    log.info("sign-in is OIDC, with %d provider(s)", len(providers))
    return authenticator, SignInFlow(engine, providers, sessions, client)


def auth_mode() -> str:
    auth_kind = os.environ.get("GAWE_AUTH", "tokens").strip().lower()
    if auth_kind not in ("tokens", "oidc"):
        raise ConfigError("GAWE_AUTH must be 'tokens' or 'oidc'")
    return auth_kind


def with_authority(stores: Stores, auth_kind: str) -> tuple[Stores, TokenAuthenticator | None]:
    """M39 D1's authority reader for the configured sign-in mode, shared by the API and the
    standalone maintenance command, so both re-read people the same way. Token mode reads the
    token file; OIDC mode reads the people tables (set by `postgres_stores`). A mode that
    can't provide one stops startup: without it no write would be checked."""
    token_auth = None
    if auth_kind == "tokens":
        token_auth = TokenAuthenticator.from_file(Path(_required("GAWE_API_TOKENS_FILE")))
        stores = replace(stores, authority=token_auth.authority())
    if stores.authority is None:
        raise ConfigError(f"GAWE_AUTH={auth_kind} provides no authority reader")
    return stores, token_auth


def create_app_from_env() -> Any:
    from gawe.api.app import create_app

    bundle = _load_bundle(_required("GAWE_APP"))
    provider = _provider_from_env()
    auth_kind = auth_mode()
    store_kind = os.environ.get("GAWE_STORE", "postgres").strip().lower()
    if auth_kind == "oidc" and store_kind != "postgres":
        # D3: sessions, invites and links must survive a restart and be shared by workers.
        raise ConfigError("GAWE_AUTH=oidc needs GAWE_STORE=postgres")
    engine = None
    if store_kind == "memory":
        stores = memory_stores()
    elif store_kind == "postgres":
        from gawe.db.session import app_database_url, make_engine

        url, least_privilege = app_database_url()
        if not least_privilege:
            log.warning(
                "the API is connecting as the database owner; run `make app-role` and set "
                "GAWE_APP_DB_PASSWORD so it uses the limited gawe_app role"
            )
        engine = make_engine(url)
        # M33: governed people changes exist in OIDC mode only (D9).
        stores = postgres_stores(engine, people=auth_kind == "oidc")
    else:
        raise ConfigError("GAWE_STORE must be 'memory' or 'postgres'")

    try:
        maintenance = MaintenanceSettings.from_env()
    except SettingsError as exc:
        raise ConfigError(str(exc)) from exc
    workers = _int_env("GAWE_WORKERS", 4)
    try:
        anchor_sinks = sinks_from_env()
    except AnchorConfigError as exc:
        raise ConfigError(str(exc)) from exc
    if not anchor_sinks:
        log.info("audit-head anchoring is off; set GAWE_ANCHOR_SINKS to turn it on")
    review_key = review_key_from_env()

    signer = PolicySigner.from_env()
    demo = None
    if getattr(provider, "ACCEPTS_MODEL_MODE", False):
        # M29: the scripted demo model. On memory stores, which have no database to edit, the
        # demo's tamper scene gets a pre-built run whose audit trail was altered.
        from gawe.demo import fixtures
        from gawe.demo.info import demo_info

        fixture_run_id = None
        if store_kind == "memory":
            fixture = fixtures.build(signer)
            fixtures.install(stores, fixture)
            fixture_run_id = fixture.run_id
        demo = demo_info(fixture_run_id)
    stores, token_auth = with_authority(stores, auth_kind)
    service = assemble(
        bundle,
        stores=stores,
        signer=signer,
        provider=provider,
        background=ThreadBackground(max_workers=workers),
        anchor_sinks=anchor_sinks,
        maintenance=maintenance,
        review_key=review_key,
    )
    if os.environ.get("GAWE_AUTO_RESUME", "1") != "0":
        service.recover_interrupted()  # pick up runs a previous process left unfinished
    origins = [o.strip() for o in os.environ.get("GAWE_CORS_ORIGINS", "").split(",") if o.strip()]
    sign_in = None
    if auth_kind == "oidc":
        authenticator, sign_in = _oidc_from_env(engine)
    else:
        assert token_auth is not None
        authenticator = token_auth
    # M36 D7: names come from `users` on Postgres, whichever way people sign in; on the memory
    # store (token mode only) from the token file.
    if engine is not None:
        from gawe.db.people_store import PostgresPeople

        people: People = PostgresPeople(engine)
    else:
        assert isinstance(authenticator, TokenAuthenticator)  # OIDC needs Postgres (checked above)
        people = authenticator.people
    return create_app(
        people=people,
        throttle=FailureThrottle(
            limit=_int_env("GAWE_AUTH_FAIL_LIMIT", DEFAULT_LIMIT),
            window_seconds=_int_env("GAWE_AUTH_FAIL_WINDOW_SECONDS", int(DEFAULT_WINDOW_SECONDS)),
        ),
        service=service,
        demo=demo,
        authenticator=authenticator,
        sign_in=sign_in,
        cors_origins=origins,
        maintenance_interval=maintenance.interval_seconds,
    )
