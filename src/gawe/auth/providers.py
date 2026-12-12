"""The operator's provider file (design D4), checked before the API starts.

`GAWE_OIDC_PROVIDERS` names a JSON file:

    {"providers": [{
        "name": "keycloak",                       # lowercase; the callback's last segment
        "display_name": "Keycloak (local)",       # shown on the sign-in page
        "issuer": "http://localhost:8080/realms/gawe",
        "client_id": "gawe-ui",
        "client_secret_env": "GAWE_OIDC_KEYCLOAK_SECRET",   # the variable's name, not the secret
        "redirect_uri": "http://localhost:3000/auth/callback/keycloak",
        "tenant_id": "00000000-0000-0000-0000-000000000001",   # the issuer decides the tenant
        "trusted_audiences": [],                  # extra ID-token audiences; normally none
        "machine_profile": "keycloak",            # rfc9068 | keycloak | entra | okta | null
        "api_audience": "gawe-api",               # needed with a machine profile
        "token_auth": "client_secret_basic",      # or client_secret_post
        "refused_return_uri": null                # optional, see below
    }]}

`refused_return_uri` opts the provider in to signing out people GAWE refuses after the provider
signed them in (not invited, disabled, an unverified email, linked elsewhere). GAWE then sends
their browser to the provider's sign-out page, which ends the provider's session and sends them
back to this address (the UI's `/login/refused`). It must be registered at the provider as a
post-logout redirect. Leave it out for a company provider whose session covers other apps:
signing out there signs the person out of those too (design D8).

Refused at startup: unknown keys; two providers sharing a name, issuer, callback address or
tenant; a callback whose last path segment isn't the provider's name; a secret variable that is
unset; an Okta machine profile on the org authorization server. Connecting then reads each
discovery document and refuses one whose issuer differs from the configured one (S2).
"""

import json
import logging
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from gawe.auth.oidc.discovery import ProviderMetadata, check_url, fetch_metadata
from gawe.auth.oidc.errors import ProviderError
from gawe.auth.oidc.keys import KeyCache, http_fetcher
from gawe.auth.oidc.machine import PROVISIONAL, MachineProfile, okta_issuer_allowed

log = logging.getLogger("gawe.auth")

NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9_]{0,127}")
TOKEN_AUTH = ("client_secret_basic", "client_secret_post")
_KEYS = {
    "name",
    "display_name",
    "issuer",
    "client_id",
    "client_secret_env",
    "redirect_uri",
    "tenant_id",
    "trusted_audiences",
    "machine_profile",
    "api_audience",
    "token_auth",
    "refused_return_uri",
}
_REQUIRED = ("name", "display_name", "issuer", "client_id", "client_secret_env", "redirect_uri")


@dataclass(frozen=True)
class ProviderConfig:
    name: str
    display_name: str
    issuer: str
    client_id: str
    redirect_uri: str
    tenant_id: str
    client_secret: str = field(repr=False)  # read from the named variable; never logged
    trusted_audiences: frozenset[str] = frozenset()
    machine_profile: MachineProfile | None = None
    api_audience: str | None = None
    token_auth: str = "client_secret_basic"
    refused_return_uri: str | None = None


@dataclass(frozen=True)
class Provider:
    """A configured provider after its discovery document was read and checked."""

    config: ProviderConfig
    metadata: ProviderMetadata
    keys: KeyCache = field(repr=False)


def _text(item: Mapping[str, Any], key: str, limit: int) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ProviderError(f"{key} must be text of at most {limit} characters")
    return value


def _one(item: Any, env: Mapping[str, str]) -> ProviderConfig:
    if not isinstance(item, dict):
        raise ProviderError("each provider must be an object")
    unknown = sorted(set(item) - _KEYS)
    if unknown:
        raise ProviderError(f"unknown provider settings: {', '.join(unknown)}")
    missing = [k for k in (*_REQUIRED, "tenant_id") if k not in item]
    if missing:
        raise ProviderError(f"provider settings missing: {', '.join(missing)}")
    name = _text(item, "name", 64)
    if not NAME.fullmatch(name):
        raise ProviderError("a provider's name is lowercase letters, digits, - and _")
    where = f"provider {name!r}"
    issuer = check_url(_text(item, "issuer", 2048), f"{where}: the issuer")
    redirect = check_url(_text(item, "redirect_uri", 2048), f"{where}: the callback address")
    parts = urlsplit(redirect)
    if parts.query or parts.path.rstrip("/").rsplit("/", 1)[-1] != name:
        raise ProviderError(f"{where}: the callback address must end with /{name}, no query")
    try:
        tenant = str(uuid.UUID(_text(item, "tenant_id", 64)))
    except ValueError:
        raise ProviderError(f"{where}: tenant_id is not a UUID") from None
    secret_env = _text(item, "client_secret_env", 128)
    if not _ENV_NAME.fullmatch(secret_env):
        raise ProviderError(f"{where}: client_secret_env must name an environment variable")
    secret = env.get(secret_env, "").strip()
    if not secret:
        raise ProviderError(f"{where}: {secret_env} is not set")
    audiences = item.get("trusted_audiences", [])
    if not isinstance(audiences, list) or not all(
        isinstance(a, str) and a and len(a) <= 255 for a in audiences
    ):
        raise ProviderError(f"{where}: trusted_audiences must be a list of text")
    raw_profile = item.get("machine_profile")
    profile = None
    api_audience = None
    if raw_profile is not None:
        try:
            profile = MachineProfile(raw_profile)
        except ValueError:
            known = ", ".join(p.value for p in MachineProfile)
            raise ProviderError(f"{where}: machine_profile must be one of {known}") from None
        api_audience = _text(item, "api_audience", 255)
        if profile is MachineProfile.OKTA and not okta_issuer_allowed(issuer):
            raise ProviderError(
                f"{where}: Okta machine tokens need a custom authorization server "
                "(an issuer ending in /oauth2/<id>)"
            )
    elif item.get("api_audience") is not None:
        raise ProviderError(f"{where}: api_audience needs a machine_profile")
    token_auth = item.get("token_auth", "client_secret_basic")
    if token_auth not in TOKEN_AUTH:
        raise ProviderError(f"{where}: token_auth must be one of {', '.join(TOKEN_AUTH)}")
    refused_return = item.get("refused_return_uri")
    if refused_return is not None:
        refused_return = check_url(
            _text(item, "refused_return_uri", 2048), f"{where}: refused_return_uri"
        )
    return ProviderConfig(
        name=name,
        display_name=_text(item, "display_name", 80),
        issuer=issuer,
        client_id=_text(item, "client_id", 255),
        redirect_uri=redirect,
        tenant_id=tenant,
        client_secret=secret,
        trusted_audiences=frozenset(audiences),
        machine_profile=profile,
        api_audience=api_audience,
        token_auth=token_auth,
        refused_return_uri=refused_return,
    )


def parse_providers(data: Any, env: Mapping[str, str]) -> list[ProviderConfig]:
    if not isinstance(data, dict) or set(data) != {"providers"}:
        raise ProviderError('the provider file must be {"providers": [...]}')
    items = data["providers"]
    if not isinstance(items, list) or not items:
        raise ProviderError("the provider file lists no providers")
    configs = [_one(item, env) for item in items]
    for what, values in (
        ("name", [c.name for c in configs]),
        ("issuer", [c.issuer for c in configs]),
        ("callback address", [c.redirect_uri for c in configs]),
        ("tenant", [c.tenant_id for c in configs]),
    ):
        if len(set(values)) != len(values):
            raise ProviderError(f"two providers share a {what}")
    for config in configs:
        if config.machine_profile in PROVISIONAL:
            log.warning(
                "provider %s uses the provisional %s machine-token profile",
                config.name,
                config.machine_profile.value if config.machine_profile else "",
            )
    return configs


def load_providers(path: Path, env: Mapping[str, str] | None = None) -> list[ProviderConfig]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProviderError(f"can't read the provider file {path}") from exc
    return parse_providers(data, os.environ if env is None else env)


def connect(configs: list[ProviderConfig], client: httpx.Client) -> dict[str, Provider]:
    """Reads and checks each provider's discovery document. Raises ProviderError."""
    providers = {}
    for config in configs:
        try:
            metadata = fetch_metadata(client, config.issuer)
        except ProviderError as exc:
            raise ProviderError(f"provider {config.name!r}: {exc}") from exc
        keys = KeyCache(http_fetcher(client, metadata.jwks_uri))
        providers[config.name] = Provider(config, metadata, keys)
    return providers
