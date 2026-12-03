"""Sorting a Bearer value before anything is looked up (design D2).

In OIDC mode a Bearer value is one of:
- a GAWE session token: `gs_` and 43 base64url characters (256 random bits), checked against the
  session store;
- a provider's machine token: three dot-separated base64url parts, checked by a profile;
- anything else, refused with nothing looked up. That includes encrypted tokens (five parts) and
  opaque provider tokens, which GAWE can't check.
"""

import re
import secrets
from enum import Enum

SESSION_PREFIX = "gs_"
_SESSION = re.compile(r"gs_[A-Za-z0-9_-]{43}")
_SIGNED_JWT = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
MAX_BEARER_CHARS = 16_384


class BearerKind(Enum):
    SESSION = "session"
    JWT = "jwt"
    INVALID = "invalid"


def classify(value: str | None) -> BearerKind:
    if not value or len(value) > MAX_BEARER_CHARS:
        return BearerKind.INVALID
    if value.startswith(SESSION_PREFIX):
        return BearerKind.SESSION if _SESSION.fullmatch(value) else BearerKind.INVALID
    if _SIGNED_JWT.fullmatch(value):
        return BearerKind.JWT
    return BearerKind.INVALID


def new_session_token() -> str:
    """A fresh session token: the prefix and 32 random bytes in base64url (43 characters)."""
    token = SESSION_PREFIX + secrets.token_urlsafe(32)
    if not _SESSION.fullmatch(token):
        raise RuntimeError("a session token has an unexpected shape")
    return token
