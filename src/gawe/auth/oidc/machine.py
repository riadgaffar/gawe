"""Machine access tokens: client-credentials tokens scripts send as Bearer (design D7).

Each provider declares one profile, or none (then scripts can't use it). Every profile needs the
signature, an allowed algorithm and key, the exact issuer, the API audience, `sub`, `exp` in the
future, `iat` not in the future and `nbf` (if present) in the past. Unlike an ID token there's
no age limit: a token works until its `exp`.

What a profile returns is (issuer, subject, client). That alone accepts nothing. The caller
accepts the token only if that subject is registered as a service with that client. Most type
markers only say "access token, not ID token"; only Entra marks app-only tokens (`idtyp: app`,
no `scp`), so elsewhere the registration is the boundary between people and services.

`keycloak` was confirmed against Keycloak 26.8.2's service-account tokens (plan S6): header
`typ` `JWT`, payload `typ` `Bearer`, the client in `azp`, the API audience in `aud`, and `sub`
the service account's user ID. `okta` stays provisional: it rests on claims not confirmed in
vendor docs, and is confirmed against a real token before it ships.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any
from urllib.parse import urlsplit

from gawe.auth.oidc.discovery import ALLOWED_ALGORITHMS
from gawe.auth.oidc.errors import TokenRejected
from gawe.auth.oidc.keys import KeyCache
from gawe.auth.oidc.verify import (
    Clock,
    audiences,
    check_issuer,
    check_subject,
    check_times,
    header_type,
    now_from,
    verify,
)

MAX_CLIENT_CHARS = 255
_OKTA_CUSTOM_PATH = re.compile(r"/oauth2/[A-Za-z0-9]+")


class MachineProfile(Enum):
    RFC9068 = "rfc9068"
    KEYCLOAK = "keycloak"
    ENTRA = "entra"
    OKTA = "okta"


PROVISIONAL = frozenset({MachineProfile.OKTA})
_BASE_REQUIRED = ("iss", "sub", "aud", "exp", "iat")
_REQUIRED = {
    MachineProfile.RFC9068: (*_BASE_REQUIRED, "client_id", "jti"),
    MachineProfile.KEYCLOAK: (*_BASE_REQUIRED, "azp", "typ"),
    MachineProfile.ENTRA: (*_BASE_REQUIRED, "azp", "ver", "idtyp"),
    MachineProfile.OKTA: (*_BASE_REQUIRED, "cid"),
}


@dataclass(frozen=True)
class MachineExpectation:
    issuer: str
    api_audience: str
    profile: MachineProfile
    algorithms: tuple[str, ...] = ALLOWED_ALGORITHMS


@dataclass(frozen=True)
class MachineClaims:
    issuer: str
    subject: str
    client_id: str
    expires_at: float  # `exp`, seconds since the epoch: an open stream stops there


def okta_issuer_allowed(issuer: str) -> bool:
    """Only a custom authorization server; Okta's org server tokens aren't for other APIs."""
    return bool(_OKTA_CUSTOM_PATH.fullmatch(urlsplit(issuer).path))


def check_machine_token(
    token: str, expected: MachineExpectation, keys: KeyCache, *, clock: Clock | None = None
) -> MachineClaims:
    profile = expected.profile
    if profile is MachineProfile.OKTA and not okta_issuer_allowed(expected.issuer):
        raise TokenRejected("profile")
    verified = verify(
        token,
        keys=keys,
        algorithms=expected.algorithms,
        issuer=expected.issuer,
        audience=expected.api_audience,
        required=_REQUIRED[profile],
    )
    claims = verified.claims
    _check_type(profile, header_type(verified.header), claims)
    check_issuer(claims, expected.issuer)
    subject = check_subject(claims)
    if expected.api_audience not in audiences(claims):
        raise TokenRejected("audience")
    check_times(claims, now_from(clock), max_age=None)
    return MachineClaims(
        issuer=expected.issuer,
        subject=subject,
        client_id=_client_id(profile, claims),
        expires_at=float(claims["exp"]),
    )


def _check_type(profile: MachineProfile, typ: str | None, claims: Mapping[str, Any]) -> None:
    if profile is MachineProfile.RFC9068:
        if typ not in ("at+jwt", "application/at+jwt"):
            raise TokenRejected("type")
        return
    if typ not in (None, "jwt"):
        raise TokenRejected("type")
    if profile is MachineProfile.KEYCLOAK and claims.get("typ") != "Bearer":
        raise TokenRejected("type")  # Keycloak marks ID tokens "ID"
    if profile is MachineProfile.ENTRA:
        if claims.get("ver") != "2.0":
            raise TokenRejected("type")
        if claims.get("idtyp") != "app" or "scp" in claims:
            raise TokenRejected("not_a_service")


def _client_id(profile: MachineProfile, claims: Mapping[str, Any]) -> str:
    name = {
        MachineProfile.RFC9068: "client_id",
        MachineProfile.KEYCLOAK: "azp",
        MachineProfile.ENTRA: "azp",
        MachineProfile.OKTA: "cid",
    }[profile]
    value = claims.get(name)
    if not isinstance(value, str) or not value or len(value) > MAX_CLIENT_CHARS:
        raise TokenRejected("client")
    return value
