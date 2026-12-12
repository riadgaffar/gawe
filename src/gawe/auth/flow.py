"""The authorization code flow with PKCE, run by the API (design D1).

`start` stores a sign-in request bound to one provider, and through it to one issuer, tenant,
client and callback address. It keeps `state` and `nonce` only as hashes, and the PKCE verifier
as is (the code exchange needs it), for ten minutes.

`finish`:
1. uses the request once, atomically: one UPDATE matching the state's hash and the provider,
   unused and unexpired. Zero rows is a refusal: a replay, an expired request and a provider
   mismatch look the same;
2. checks `iss` from the authorization response (RFC 9207): required when the provider
   advertises it, and checked whenever it is present. This happens before the code goes
   anywhere;
3. exchanges the code at the stored provider, with the stored callback address and verifier;
4. checks the ID token against the stored issuer, client and nonce (D6);
5. links or finds the person and opens a session (D5).

Every refusal is a `SignInFailed` with a fixed code, never a value from the request.
"""

import base64
import hashlib
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote_plus, urlencode

import httpx
from sqlalchemy import Engine, text

from gawe.auth.linking import SignedIn, SignInRefused, sign_in_person
from gawe.auth.oidc.discovery import TIMEOUT_SECONDS
from gawe.auth.oidc.errors import TokenRejected
from gawe.auth.oidc.id_tokens import IdTokenExpectation, check_id_token, nonce_hash
from gawe.auth.providers import Provider
from gawe.auth.sessions import SessionStore

log = logging.getLogger("gawe.auth")

REQUEST_LIFETIME = timedelta(minutes=10)
SCOPE = "openid email profile"


def refused_signout_url(provider: Provider, id_token: str) -> str | None:
    """OIDC RP-Initiated Logout for a person GAWE refused, or None unless the provider opted in
    and publishes a sign-out endpoint. `id_token_hint` is the ID token GAWE just checked, so the
    provider ends that session without asking; it is the refused person's own token, sent back
    to the provider that issued it."""
    endpoint = provider.metadata.end_session_endpoint
    back = provider.config.refused_return_uri
    if endpoint is None or back is None:
        return None
    query = urlencode(
        {
            "id_token_hint": id_token,
            "client_id": provider.config.client_id,
            "post_logout_redirect_uri": back,
        }
    )
    return f"{endpoint}{'&' if '?' in endpoint else '?'}{query}"


class SignInFailed(Exception):
    """The sign-in can't finish. `code` is one of a fixed set, for logs; callers see only that
    the sign-in was refused. `signout_url` is set only when the provider signed the person in,
    GAWE refused them, and the provider opted in (`refused_return_uri`): the browser goes there
    to end the provider's session, so the next sign-in asks for a password again."""

    def __init__(self, code: str, signout_url: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.signout_url = signout_url


@dataclass(frozen=True)
class StartedSignIn:
    authorization_url: str
    state: str
    expires_at: datetime


@dataclass(frozen=True)
class _Request:
    tenant_id: str
    issuer: str
    client_id: str
    redirect_uri: str
    nonce_sha256: str
    code_verifier: str


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


_USE_ONCE = text(
    "UPDATE oidc_sign_ins SET used_at = :now "
    "WHERE state_sha256 = :state AND provider = :provider "
    "AND used_at IS NULL AND expires_at > :now "
    "RETURNING CAST(tenant_id AS text) AS tenant_id, issuer, client_id, redirect_uri, "
    "nonce_sha256, code_verifier"
)


class SignInFlow:
    def __init__(
        self,
        engine: Engine,
        providers: Mapping[str, Provider],
        sessions: SessionStore,
        client: httpx.Client,
    ) -> None:
        self._engine = engine
        self._providers = dict(providers)
        self._sessions = sessions
        self._client = client

    def provider_views(self) -> list[dict[str, str | None]]:
        """Each provider for the sign-in page: its name, display name, and where a person signs
        out at the provider (None if it publishes no sign-out address). GAWE's own sign-out
        ends only the GAWE session (D8); the page offers this link for the provider's."""
        views: list[dict[str, str | None]] = []
        for p in self._providers.values():
            endpoint = p.metadata.end_session_endpoint
            signout = None
            if endpoint is not None:
                joiner = "&" if "?" in endpoint else "?"
                signout = f"{endpoint}{joiner}{urlencode({'client_id': p.config.client_id})}"
            views.append(
                {
                    "name": p.config.name,
                    "display_name": p.config.display_name,
                    "signout_url": signout,
                }
            )
        return views

    def start(self, name: str) -> StartedSignIn:
        provider = self._providers.get(name)
        if provider is None:
            raise SignInFailed("unknown_provider")
        config = provider.config
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)  # 86 characters, within PKCE's 43-128
        now = self._sessions.now()
        expires_at = now + REQUEST_LIFETIME
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO oidc_sign_ins (state_sha256, tenant_id, provider, issuer, "
                    "client_id, redirect_uri, nonce_sha256, code_verifier, created_at, "
                    "expires_at) VALUES (:state, CAST(:tenant AS uuid), :provider, :issuer, "
                    ":client, :redirect, :nonce, :verifier, :now, :expires)"
                ),
                {
                    "state": _sha256(state),
                    "tenant": config.tenant_id,
                    "provider": config.name,
                    "issuer": config.issuer,
                    "client": config.client_id,
                    "redirect": config.redirect_uri,
                    "nonce": nonce_hash(nonce),
                    "verifier": verifier,
                    "now": now,
                    "expires": expires_at,
                },
            )
        query = urlencode(
            {
                "response_type": "code",
                "client_id": config.client_id,
                "redirect_uri": config.redirect_uri,
                "scope": SCOPE,
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge(verifier),
                "code_challenge_method": "S256",
            }
        )
        endpoint = provider.metadata.authorization_endpoint
        joiner = "&" if "?" in endpoint else "?"
        return StartedSignIn(f"{endpoint}{joiner}{query}", state, expires_at)

    def sign_out(self, token: str | None) -> None:
        """Revokes the GAWE session behind `token`, if any. It doesn't sign the person out of
        their provider, which would end their other apps' sessions too (D8)."""
        self._sessions.revoke(token)

    def finish(self, name: str, *, code: str, state: str, iss: str | None) -> SignedIn:
        try:
            return self._finish(name, code=code, state=state, iss=iss)
        except SignInFailed as exc:
            log.warning("sign-in refused: %s", exc.code)  # INFO never reaches the API's log
            raise

    def _finish(self, name: str, *, code: str, state: str, iss: str | None) -> SignedIn:
        provider = self._providers.get(name)
        request = self._use_once(name, state)
        if provider is None or request is None:
            raise SignInFailed("sign_in_request")
        config = provider.config
        if (request.issuer, request.client_id, request.redirect_uri, request.tenant_id) != (
            config.issuer,
            config.client_id,
            config.redirect_uri,
            config.tenant_id,
        ):
            raise SignInFailed("provider_changed")  # the operator changed it meanwhile
        # RFC 9207, before the code is sent anywhere.
        if iss is None:
            if provider.metadata.iss_in_response:
                raise SignInFailed("iss_missing")
        elif iss != request.issuer:
            raise SignInFailed("iss")
        id_token = self._exchange(provider, request, code)
        try:
            claims = check_id_token(
                id_token,
                IdTokenExpectation(
                    issuer=request.issuer,
                    client_id=request.client_id,
                    nonce_sha256=request.nonce_sha256,
                    algorithms=provider.metadata.id_token_algorithms,
                    trusted_audiences=config.trusted_audiences,
                ),
                provider.keys,
                clock=lambda: self._sessions.now().timestamp(),
            )
        except TokenRejected as exc:
            raise SignInFailed(f"id_token_{exc.code}") from None
        if claims.name_problem is not None:
            # M36 D1: a bad name never refuses anyone; it keeps the stored name. The log names the
            # provider and the reason, never the value.
            log.warning(
                "ignored the name in an ID token from provider %s: %s",
                provider.config.name,
                claims.name_problem,
            )
        try:
            return sign_in_person(
                self._engine,
                self._sessions,
                tenant_id=request.tenant_id,
                issuer=claims.issuer,
                subject=claims.subject,
                email=claims.email,
                email_verified=claims.email_verified,
                name=claims.name,
            )
        except SignInRefused as exc:
            raise SignInFailed(exc.code, refused_signout_url(provider, id_token)) from None

    def _use_once(self, name: str, state: str) -> _Request | None:
        with self._engine.begin() as conn:
            row = (
                conn.execute(
                    _USE_ONCE,
                    {"state": _sha256(state), "provider": name, "now": self._sessions.now()},
                )
                .mappings()
                .first()
            )
        return None if row is None else _Request(**row)

    def _exchange(self, provider: Provider, request: _Request, code: str) -> str:
        config = provider.config
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": request.redirect_uri,
            "code_verifier": request.code_verifier,
        }
        headers = {"Accept": "application/json"}
        if config.token_auth == "client_secret_post":
            form |= {"client_id": config.client_id, "client_secret": config.client_secret}
        else:
            # RFC 6749 2.3.1: both parts form-encoded before Basic.
            pair = f"{quote_plus(config.client_id)}:{quote_plus(config.client_secret)}"
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
        try:
            response = self._client.post(
                provider.metadata.token_endpoint,
                data=form,
                headers=headers,
                timeout=TIMEOUT_SECONDS,
                follow_redirects=False,
            )
        except httpx.HTTPError:
            raise SignInFailed("token_endpoint") from None
        if response.status_code != 200:
            raise SignInFailed("token_endpoint")
        try:
            body = response.json()
        except ValueError:
            raise SignInFailed("token_endpoint") from None
        id_token = body.get("id_token") if isinstance(body, dict) else None
        if not isinstance(id_token, str) or not id_token:
            raise SignInFailed("token_endpoint")
        return id_token
