"""The ID-token profile (design D6), following OpenID Connect Core 1.0 with errata set 2.

Required and present: `iss`, `sub`, `aud`, `exp`, `iat` and `nonce` (GAWE always sends a nonce).
`iss` exact; `aud` contains the client, and any other audience must be trusted; `azp`, if present,
is the client (it isn't required, and its absence is never a reason to refuse); `exp` future,
`nbf` (if present) past, `iat` within ten minutes; the received nonce's hash equals the stored
hash. The header's `typ`, if present, is JWT: an access token is never an ID token.
"""

import hashlib
import hmac
from collections.abc import Iterable
from dataclasses import dataclass, field

from gawe.auth.names import check_name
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

ID_TOKEN_MAX_AGE = 600.0
REQUIRED = ("iss", "sub", "aud", "exp", "iat", "nonce")


def nonce_hash(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IdTokenExpectation:
    issuer: str
    client_id: str
    nonce_sha256: str
    algorithms: tuple[str, ...]
    trusted_audiences: frozenset[str] = field(default_factory=frozenset)


@dataclass(frozen=True)
class IdTokenClaims:
    issuer: str
    subject: str
    email: str | None
    email_verified: bool
    # M36: the person's name for display, when the provider put a usable one in the ID token.
    # `name_problem` is the reason code when a `name` claim was present but refused; both are None
    # when there was no `name` claim.
    name: str | None = None
    name_problem: str | None = None


def check_id_token(
    token: str, expected: IdTokenExpectation, keys: KeyCache, *, clock: Clock | None = None
) -> IdTokenClaims:
    verified = verify(
        token,
        keys=keys,
        algorithms=expected.algorithms,
        issuer=expected.issuer,
        audience=expected.client_id,
        required=REQUIRED,
    )
    if header_type(verified.header) not in (None, "jwt"):
        raise TokenRejected("type")
    claims = verified.claims
    check_issuer(claims, expected.issuer)
    subject = check_subject(claims)
    _check_audience(audiences(claims), expected.client_id, expected.trusted_audiences)
    if "azp" in claims and claims["azp"] != expected.client_id:
        raise TokenRejected("authorized_party")
    check_times(claims, now_from(clock), max_age=ID_TOKEN_MAX_AGE)
    nonce = claims.get("nonce")
    if not isinstance(nonce, str) or not hmac.compare_digest(
        nonce_hash(nonce), expected.nonce_sha256
    ):
        raise TokenRejected("nonce")
    email = claims.get("email")
    named = check_name(claims["name"]) if "name" in claims else None
    return IdTokenClaims(
        issuer=expected.issuer,
        subject=subject,
        email=email if isinstance(email, str) and email else None,
        # Only the JSON value true counts; "true" as a string does not.
        email_verified=claims.get("email_verified") is True,
        name=named.name if named else None,
        name_problem=named.problem if named else None,
    )


def _check_audience(found: Iterable[str], client_id: str, trusted: frozenset[str]) -> None:
    found = tuple(found)
    if client_id not in found:
        raise TokenRejected("audience")
    if any(a != client_id and a not in trusted for a in found):
        raise TokenRejected("audience")
