"""The checks every provider token goes through: format, algorithm, key, signature, issuer,
audience and the required claims' presence. The ID-token and machine-token profiles add theirs.

PyJWT checks `exp`, `iat` and `nbf` only when they're present, so each profile lists what it
requires and PyJWT refuses a token without them. GAWE then checks every value it relies on
itself, with its own clock, so the profiles' rules don't depend on library defaults.
"""

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import jwt

from gawe.auth.oidc.discovery import ALLOWED_ALGORITHMS
from gawe.auth.oidc.errors import TokenRejected
from gawe.auth.oidc.keys import KeyCache

LEEWAY_SECONDS = 60
MAX_SUBJECT_CHARS = 255

Clock = Callable[[], float]


@dataclass(frozen=True)
class Verified:
    header: Mapping[str, Any]
    claims: Mapping[str, Any]


def _rejected_for(exc: jwt.PyJWTError) -> TokenRejected:
    if isinstance(exc, jwt.MissingRequiredClaimError):
        return TokenRejected("missing_claim")
    if isinstance(exc, jwt.ExpiredSignatureError):
        return TokenRejected("expired")
    if isinstance(exc, jwt.ImmatureSignatureError):
        return TokenRejected("not_yet_valid")
    if isinstance(exc, jwt.InvalidIssuedAtError):
        return TokenRejected("issued_at")
    if isinstance(exc, jwt.InvalidIssuerError):
        return TokenRejected("issuer")
    if isinstance(exc, jwt.InvalidAudienceError):
        return TokenRejected("audience")
    if isinstance(exc, jwt.InvalidAlgorithmError):
        return TokenRejected("algorithm")
    if isinstance(exc, jwt.InvalidSignatureError):
        return TokenRejected("signature")
    return TokenRejected("format")


def verify(
    token: str,
    *,
    keys: KeyCache,
    algorithms: Iterable[str],
    issuer: str,
    audience: str,
    required: Iterable[str],
) -> Verified:
    allowed = [a for a in algorithms if a in ALLOWED_ALGORITHMS]
    if token.count(".") != 2:
        raise TokenRejected("format")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise TokenRejected("format") from exc
    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in allowed:
        raise TokenRejected("algorithm")
    if "crit" in header or "jku" in header or "x5u" in header or "jwk" in header:
        raise TokenRejected("format")  # nothing in the header may point GAWE at another key
    key = keys.key_for(header.get("kid"), alg)
    try:
        decoded = jwt.decode_complete(
            token,
            key=key,
            algorithms=[alg],
            issuer=issuer,
            audience=audience,
            leeway=LEEWAY_SECONDS,
            options={
                "verify_signature": True,
                "verify_exp": True,
                "verify_nbf": True,
                "verify_iat": True,
                "verify_iss": True,
                "verify_aud": True,
                "require": list(required),
            },
        )
    except jwt.PyJWTError as exc:
        raise _rejected_for(exc) from exc
    claims = decoded["payload"]
    if not isinstance(claims, dict):
        raise TokenRejected("format")
    return Verified(header=header, claims=claims)


def check_issuer(claims: Mapping[str, Any], issuer: str) -> None:
    if claims.get("iss") != issuer:
        raise TokenRejected("issuer")


def check_subject(claims: Mapping[str, Any]) -> str:
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject or len(subject) > MAX_SUBJECT_CHARS:
        raise TokenRejected("subject")
    return subject


def audiences(claims: Mapping[str, Any]) -> tuple[str, ...]:
    value = claims.get("aud")
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and value and all(isinstance(a, str) for a in value):
        return tuple(value)
    raise TokenRejected("audience")


def _number(claims: Mapping[str, Any], name: str) -> float:
    value = claims.get(name)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TokenRejected("missing_claim" if value is None else "format")
    return float(value)


def check_times(claims: Mapping[str, Any], now: float, *, max_age: float | None) -> None:
    """`exp` in the future, `nbf` (if present) in the past, `iat` not in the future, and, with
    `max_age`, `iat` no older than that. Each with the same allowed clock difference."""
    if _number(claims, "exp") <= now - LEEWAY_SECONDS:
        raise TokenRejected("expired")
    if "nbf" in claims and _number(claims, "nbf") > now + LEEWAY_SECONDS:
        raise TokenRejected("not_yet_valid")
    issued = _number(claims, "iat")
    if issued > now + LEEWAY_SECONDS:
        raise TokenRejected("issued_at")
    if max_age is not None and issued < now - max_age - LEEWAY_SECONDS:
        raise TokenRejected("issued_at")


def header_type(header: Mapping[str, Any]) -> str | None:
    value = header.get("typ")
    if value is None:
        return None
    if not isinstance(value, str):
        raise TokenRejected("type")
    return value.lower()


def now_from(clock: Clock | None) -> float:
    return (clock or time.time)()
