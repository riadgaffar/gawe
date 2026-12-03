"""Who is calling: the `Identity` the rest of the API sees, and the `Authenticator` interface.

Two authenticators exist, one per deployment (`GAWE_AUTH`):
- `TokenAuthenticator` (token mode, the default, for development and the demo): random secrets
  given out of band. The server keeps only their SHA-256 hashes (in a JSON file named by
  `GAWE_API_TOKENS_FILE`), so a leaked config file doesn't leak working credentials. Each hash
  maps to a fixed identity: tenant, user and roles.
- `gawe.auth.authenticator.OidcAuthenticator` (M32): GAWE sessions for people and provider
  tokens for registered services, with roles from the database.
"""

import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Protocol

MIN_TOKEN_CHARS = 32


class AuthError(Exception):
    """The request carries no valid credentials."""


PERSON = "person"
SERVICE = "service"


@dataclass(frozen=True)
class Identity:
    tenant_id: str
    user_id: str
    roles: frozenset[str]
    # M32: a service (a script with a provider token) is limited to a few routes and its own
    # runs. `ends_at` is when the credential stops working (a session's absolute end or a
    # token's `exp`); an open stream stops there. Token mode leaves both at their defaults.
    kind: str = PERSON
    ends_at: datetime | None = None

    @property
    def is_service(self) -> bool:
        return self.kind == SERVICE


class Authenticator(Protocol):
    # Whether an open event stream must check the caller again while it runs (M32, D2).
    rechecks_streams: bool

    def authenticate(self, token: str | None) -> Identity:
        """The caller behind a Bearer value. Raises AuthError."""
        ...

    def recheck(self, who: Identity, token: str | None) -> bool:
        """For an open stream: the credential still works and names the same caller. Never
        records use: a stream left open doesn't keep a session alive."""
        ...


def hash_token(token: str) -> str:
    return sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(32)


def parse_bearer(header: str | None) -> str | None:
    """The token from an `Authorization: Bearer <token>` header, or None."""
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    value = value.strip()
    if scheme.lower() != "bearer" or not value:
        return None
    return value


class TokenAuthenticator:
    rechecks_streams = False  # token mode keeps today's streams

    def __init__(self, identities_by_token_hash: Mapping[str, Identity]) -> None:
        for digest in identities_by_token_hash:
            if len(digest) != 64 or digest != digest.lower():
                raise ValueError("token entries must be lowercase SHA-256 hex digests")
        self._identities = dict(identities_by_token_hash)

    @classmethod
    def from_file(cls, path: Path) -> "TokenAuthenticator":
        data = json.loads(path.read_text(encoding="utf-8"))
        entries: dict[str, Identity] = {}
        for item in data["tokens"]:
            entries[item["sha256"]] = Identity(
                tenant_id=item["tenant_id"],
                user_id=item["user_id"],
                roles=frozenset(item.get("roles", [])),
            )
        return cls(entries)

    def authenticate(self, token: str | None) -> Identity:
        # Looking up the hash of the presented token reveals nothing about any stored secret.
        if not token or len(token) < MIN_TOKEN_CHARS:
            raise AuthError("invalid credentials")
        identity = self._identities.get(hash_token(token))
        if identity is None:
            raise AuthError("invalid credentials")
        return identity

    def recheck(self, who: Identity, token: str | None) -> bool:
        return True
