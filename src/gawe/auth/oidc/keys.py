"""A provider's signing keys, from the `jwks_uri` in its own discovery document only.

Keys are fetched on first use and kept. A token naming a key GAWE doesn't have makes GAWE fetch
the set again, but at most once a minute per provider, so a stream of made-up key ids can't turn
GAWE into a load generator against the provider. The set is also refreshed on use once it is an
hour old, so a key the provider withdrew stops working within the hour.
"""

import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

import httpx
import jwt

from gawe.auth.oidc.discovery import ALLOWED_ALGORITHMS, TIMEOUT_SECONDS
from gawe.auth.oidc.errors import KeysUnavailable, TokenRejected

UNKNOWN_KID_INTERVAL = 60.0
MAX_AGE = 3600.0
_KEY_TYPES = {"RS256": ("RSA", None), "PS256": ("RSA", None), "ES256": ("EC", "P-256")}

KeySetFetcher = Callable[[], Mapping[str, Any]]


def http_fetcher(client: httpx.Client, jwks_uri: str) -> KeySetFetcher:
    def fetch() -> Mapping[str, Any]:
        try:
            response = client.get(jwks_uri, timeout=TIMEOUT_SECONDS, follow_redirects=False)
        except httpx.HTTPError as exc:
            raise KeysUnavailable() from exc
        if response.status_code != 200:
            raise KeysUnavailable()
        try:
            data = response.json()
        except ValueError as exc:
            raise KeysUnavailable() from exc
        if not isinstance(data, dict):
            raise KeysUnavailable()
        return data

    return fetch


class KeyCache:
    def __init__(self, fetch: KeySetFetcher, *, clock: Callable[[], float] = time.monotonic):
        self._fetch = fetch
        self._clock = clock
        self._keys: dict[str, Mapping[str, Any]] = {}
        self._fetched_at: float | None = None
        self._lock = threading.Lock()

    def key_for(self, kid: object, alg: str) -> Any:
        """The public key for `kid`, usable with `alg`. Raises TokenRejected('unknown_key')."""
        if not isinstance(kid, str) or not kid or alg not in ALLOWED_ALGORITHMS:
            raise TokenRejected("unknown_key")
        with self._lock:
            now = self._clock()
            stale = self._fetched_at is None or now - self._fetched_at >= MAX_AGE
            may_refetch = self._fetched_at is None or now - self._fetched_at >= UNKNOWN_KID_INTERVAL
            if stale or (kid not in self._keys and may_refetch):
                self._refresh(now)
            jwk = self._keys.get(kid)
        if jwk is None:
            raise TokenRejected("unknown_key")
        kty, crv = _KEY_TYPES[alg]
        if jwk.get("kty") != kty or (crv is not None and jwk.get("crv") != crv):
            raise TokenRejected("unknown_key")
        if "alg" in jwk and jwk["alg"] != alg:
            raise TokenRejected("unknown_key")
        try:
            return jwt.PyJWK(dict(jwk), algorithm=alg).key
        except jwt.PyJWTError as exc:
            raise TokenRejected("unknown_key") from exc

    def _refresh(self, now: float) -> None:
        self._fetched_at = now  # even a failure waits the interval before the next try
        data = self._fetch()
        entries = data.get("keys")
        if not isinstance(entries, list):
            raise KeysUnavailable()
        keys: dict[str, Mapping[str, Any]] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            kid = entry.get("kid")
            if not isinstance(kid, str) or not kid or entry.get("use", "sig") != "sig":
                continue
            if "d" in entry or "k" in entry:
                continue  # a private or symmetric key has no business in a public key set
            keys[kid] = entry
        self._keys = keys
