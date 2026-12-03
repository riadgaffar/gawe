"""OIDC mode's authenticator (design D2, D7).

Every Bearer value is sorted before anything is looked up:
- `gs_` and 43 characters: a GAWE session, checked in one query (sessions.py);
- three dot-separated parts: a provider's machine token. The unverified `iss` only picks which
  provider's profile checks it; that profile then checks the signature, the exact issuer and
  everything else. The token is accepted only if its (issuer, subject) is a registered, active
  service with the same client, in the tenant that issuer signs in to;
- anything else: refused, with nothing looked up.

Roles come from the database each request, so a role change applies to the next request.
"""

import logging
from collections.abc import Mapping
from datetime import UTC, datetime

import jwt
from sqlalchemy import Engine

from gawe.api.auth import PERSON, SERVICE, AuthError, Identity
from gawe.auth.bearer import BearerKind, classify
from gawe.auth.linking import SignInRefused, find_service, service_is_active
from gawe.auth.oidc.errors import TokenRejected
from gawe.auth.oidc.machine import MachineExpectation, check_machine_token
from gawe.auth.providers import Provider
from gawe.auth.roles import RoleResolver
from gawe.auth.sessions import SessionStore

log = logging.getLogger("gawe.auth")


class OidcAuthenticator:
    rechecks_streams = True

    def __init__(
        self,
        engine: Engine,
        sessions: SessionStore,
        providers: Mapping[str, Provider],
        roles: RoleResolver,
    ) -> None:
        self._engine = engine
        self._sessions = sessions
        self._roles = roles
        # Only providers with a machine-token profile accept scripts, keyed by exact issuer.
        self._machine = {
            p.config.issuer: p for p in providers.values() if p.config.machine_profile is not None
        }

    def authenticate(self, token: str | None) -> Identity:
        kind = classify(token)
        if kind is BearerKind.SESSION:
            return self._person(token)
        if kind is BearerKind.JWT and token is not None:
            return self._service(token)
        raise AuthError("invalid credentials")

    def _person(self, token: str | None) -> Identity:
        user = self._sessions.check(token)
        if user is None:
            raise AuthError("invalid credentials")
        return Identity(
            tenant_id=user.tenant_id,
            user_id=user.user_id,
            roles=self._roles.roles(user.tenant_id, user.user_id),
            kind=PERSON,
            ends_at=user.expires_at,
        )

    def _service(self, token: str) -> Identity:
        try:
            issuer = jwt.decode(token, options={"verify_signature": False}).get("iss")
        except jwt.PyJWTError:
            raise AuthError("invalid credentials") from None
        provider = self._machine.get(issuer) if isinstance(issuer, str) else None
        profile = provider.config.machine_profile if provider is not None else None
        if provider is None or profile is None:
            raise AuthError("invalid credentials")
        config = provider.config
        try:
            claims = check_machine_token(
                token,
                MachineExpectation(
                    issuer=config.issuer,
                    api_audience=config.api_audience or "",
                    profile=profile,
                ),
                provider.keys,
                clock=lambda: self._sessions.now().timestamp(),
            )
            service = find_service(
                self._engine,
                issuer=claims.issuer,
                subject=claims.subject,
                client_id=claims.client_id,
            )
        except (TokenRejected, SignInRefused) as exc:
            log.info("service token refused: %s", exc.code)
            raise AuthError("invalid credentials") from None
        if service.tenant_id != config.tenant_id:
            log.info("service token refused: tenant")
            raise AuthError("invalid credentials")
        return Identity(
            tenant_id=service.tenant_id,
            user_id=service.user_id,
            roles=self._roles.roles(service.tenant_id, service.user_id),
            kind=SERVICE,
            ends_at=datetime.fromtimestamp(claims.expires_at, UTC),
        )

    def recheck(self, who: Identity, token: str | None) -> bool:
        """For an open stream, without recording use. The stream checks `ends_at` itself."""
        if who.is_service:
            return service_is_active(self._engine, who.tenant_id, who.user_id)
        user = self._sessions.check(token, touch=False)
        return user is not None and (user.tenant_id, user.user_id) == (who.tenant_id, who.user_id)
