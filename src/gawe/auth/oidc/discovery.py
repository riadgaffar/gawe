"""A provider's discovery document, read once at startup and checked before anything uses it.

Refused: an issuer that differs from the configured one by even one character; endpoints that
aren't https (plain http only on this machine, for a local Keycloak); a provider that lists its
PKCE methods without S256; one whose ID tokens can't be signed with an algorithm GAWE allows.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from gawe.auth.oidc.errors import ProviderError

# The only signing algorithms GAWE accepts, for any token. Never "none", never HMAC.
ALLOWED_ALGORITHMS = ("RS256", "PS256", "ES256")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class ProviderMetadata:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    id_token_algorithms: tuple[str, ...]
    # RFC 9207: the provider puts `iss` in its authorization responses.
    iss_in_response: bool
    # OpenID Connect RP-Initiated Logout: where a person signs out at the provider. Only shown
    # to people as a link after they sign out of GAWE; GAWE never calls it.
    end_session_endpoint: str | None = None


def check_url(url: object, what: str) -> str:
    """`url` if it is https (or http to this machine) with a host and no fragment or credentials."""
    if not isinstance(url, str) or not url:
        raise ProviderError(f"{what} is missing")
    parts = urlsplit(url)
    host = parts.hostname or ""
    local_http = parts.scheme == "http" and host in _LOOPBACK
    if parts.scheme != "https" and not local_http:
        raise ProviderError(f"{what} must use https")
    if not host or parts.fragment or parts.username or parts.password:
        raise ProviderError(f"{what} is not a plain address")
    return url


def discovery_url(issuer: str) -> str:
    return issuer.rstrip("/") + "/.well-known/openid-configuration"


def parse_metadata(document: Mapping[str, Any], expected_issuer: str) -> ProviderMetadata:
    check_url(expected_issuer, "the issuer")
    if document.get("issuer") != expected_issuer:
        raise ProviderError("the provider's issuer differs from the configured issuer")
    methods = document.get("code_challenge_methods_supported")
    if methods is not None and (not isinstance(methods, list) or "S256" not in methods):
        raise ProviderError("the provider lists its PKCE methods without S256")
    listed = document.get("id_token_signing_alg_values_supported")
    if not isinstance(listed, list):
        raise ProviderError("the provider lists no ID token signing algorithms")
    algorithms = tuple(a for a in ALLOWED_ALGORITHMS if a in listed)
    if not algorithms:
        raise ProviderError("the provider signs ID tokens with no algorithm GAWE accepts")
    types = document.get("response_types_supported")
    if not isinstance(types, list) or "code" not in types:
        raise ProviderError("the provider doesn't support the authorization code flow")
    return ProviderMetadata(
        issuer=expected_issuer,
        authorization_endpoint=check_url(
            document.get("authorization_endpoint"), "the authorization endpoint"
        ),
        token_endpoint=check_url(document.get("token_endpoint"), "the token endpoint"),
        jwks_uri=check_url(document.get("jwks_uri"), "the key set address"),
        id_token_algorithms=algorithms,
        iss_in_response=document.get("authorization_response_iss_parameter_supported") is True,
        end_session_endpoint=_optional_url(document.get("end_session_endpoint")),
    )


def _optional_url(url: object) -> str | None:
    """An address the provider may leave out. One that isn't https (or http to this machine) is
    dropped rather than refused: sign-in doesn't depend on it."""
    if url is None:
        return None
    try:
        return check_url(url, "the sign-out endpoint")
    except ProviderError:
        return None


def fetch_metadata(client: httpx.Client, issuer: str) -> ProviderMetadata:
    """Reads and checks the issuer's discovery document."""
    url = discovery_url(check_url(issuer, "the issuer"))
    try:
        response = client.get(url, timeout=TIMEOUT_SECONDS, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise ProviderError("the provider's discovery document is unreachable") from exc
    if response.status_code != 200:
        raise ProviderError(f"the provider's discovery document answered {response.status_code}")
    try:
        document = response.json()
    except ValueError as exc:
        raise ProviderError("the provider's discovery document is not JSON") from exc
    if not isinstance(document, dict):
        raise ProviderError("the provider's discovery document is not an object")
    return parse_metadata(document, issuer)
