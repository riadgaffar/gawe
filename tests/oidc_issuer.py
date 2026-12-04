"""A provider built in the test (M32): its own keys, a discovery document and a key set, served
through httpx's mock transport, and tokens signed with any header and claims, including the
broken ones the checks must refuse."""

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Mapping
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from gawe.auth.oidc.discovery import discovery_url
from gawe.auth.oidc.keys import KeyCache, http_fetcher

ISSUER = "https://idp.example.test/realms/acme"
CLIENT_ID = "gawe-ui"
API_AUDIENCE = "gawe-api"
NONCE = "n-0S6_WzA2Mj"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class TestIssuer:
    __test__ = False  # not a pytest class

    def __init__(self, issuer: str = ISSUER) -> None:
        self.issuer = issuer
        self.rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.ec = ec.generate_private_key(ec.SECP256R1())
        self.kids = {"rsa-1": self.rsa, "ec-1": self.ec}
        self.jwks_fetches = 0
        self.metadata_overrides: dict[str, Any] = {}
        # The token endpoint: tests set a handler; every request is kept.
        self.token_handler: Any = None
        self.token_requests: list[httpx.Request] = []

    # -- keys ---------------------------------------------------------------------------

    def rotate(self) -> str:
        """Adds a new RSA key and drops the old one; returns the new kid."""
        new = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        kid = f"rsa-{len(self.kids) + 1}"
        self.kids = {k: v for k, v in self.kids.items() if k != "rsa-1"} | {kid: new}
        self.rsa = new
        return kid

    def jwks(self) -> dict[str, Any]:
        keys = []
        for kid, key in self.kids.items():
            jwk = json.loads(
                jwt.algorithms.get_default_algorithms()[
                    "RS256" if isinstance(key, rsa.RSAPrivateKey) else "ES256"
                ].to_jwk(key.public_key())
            )
            jwk.update({"kid": kid, "use": "sig"})
            keys.append(jwk)
        return {"keys": keys}

    def public_pem(self) -> bytes:
        return self.rsa.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )

    # -- serving ------------------------------------------------------------------------

    def discovery(self) -> dict[str, Any]:
        doc = {
            "issuer": self.issuer,
            "authorization_endpoint": f"{self.issuer}/auth",
            "token_endpoint": f"{self.issuer}/token",
            "jwks_uri": f"{self.issuer}/certs",
            "end_session_endpoint": f"{self.issuer}/logout",
            "response_types_supported": ["code"],
            "id_token_signing_alg_values_supported": ["RS256", "PS256", "ES256", "HS256"],
            "code_challenge_methods_supported": ["plain", "S256"],
            "authorization_response_iss_parameter_supported": True,
        }
        doc.update(self.metadata_overrides)
        return doc

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if url == discovery_url(self.issuer):
                return httpx.Response(200, json=self.discovery())
            if url == f"{self.issuer}/certs":
                self.jwks_fetches += 1
                return httpx.Response(200, json=self.jwks())
            if url == f"{self.issuer}/token" and request.method == "POST":
                self.token_requests.append(request)
                if self.token_handler is None:
                    return httpx.Response(400, json={"error": "invalid_grant"})
                response: httpx.Response = self.token_handler(request)
                return response
            return httpx.Response(404)

        return httpx.MockTransport(handle)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=self.transport())

    def key_cache(self, clock: Any = None) -> KeyCache:
        fetch = http_fetcher(self.client(), f"{self.issuer}/certs")
        return KeyCache(fetch) if clock is None else KeyCache(fetch, clock=clock)

    # -- tokens -------------------------------------------------------------------------

    def sign(
        self,
        claims: Mapping[str, Any],
        *,
        alg: str = "RS256",
        kid: str | None = None,
        headers: Mapping[str, Any] | None = None,
    ) -> str:
        if kid is None:
            kid = "ec-1" if alg == "ES256" else next(k for k in self.kids if k.startswith("rsa"))
        key = self.kids[kid]
        return jwt.encode(dict(claims), key, algorithm=alg, headers={"kid": kid, **(headers or {})})

    def sign_raw(self, header: Mapping[str, Any], claims: Mapping[str, Any], secret: bytes) -> str:
        """An HS256 token with any header, for `alg: none` and key-confusion attacks."""
        signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
        if header.get("alg") == "none":
            return signing_input + "."
        mac = hmac.new(secret, signing_input.encode(), hashlib.sha256).digest()
        return f"{signing_input}.{_b64(mac)}"

    def id_claims(self, **overrides: Any) -> dict[str, Any]:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "sub": "person-1",
            "aud": CLIENT_ID,
            "exp": now + 300,
            "iat": now,
            "nonce": NONCE,
            "email": "ann@example.test",
            "email_verified": True,
        }
        claims.update(overrides)
        return {k: v for k, v in claims.items() if v is not DROP}

    def access_claims(self, **overrides: Any) -> dict[str, Any]:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "sub": "svc-1",
            "aud": API_AUDIENCE,
            "exp": now + 3600,
            "iat": now,
        }
        claims.update(overrides)
        return {k: v for k, v in claims.items() if v is not DROP}


class _Drop:
    def __repr__(self) -> str:
        return "DROP"


DROP: Any = _Drop()  # pass as a claim's value to leave the claim out
