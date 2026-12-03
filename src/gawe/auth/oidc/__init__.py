"""OpenID Connect: provider metadata, signing keys, ID tokens and machine access tokens (M32).

Everything here checks a token against what GAWE expects and either returns the few claims GAWE
uses or raises `TokenRejected` with a short fixed code. Codes never carry the token or its
claims, so they can be logged and counted safely.
"""

from gawe.auth.oidc.errors import KeysUnavailable, ProviderError, TokenRejected

__all__ = ["KeysUnavailable", "ProviderError", "TokenRejected"]
