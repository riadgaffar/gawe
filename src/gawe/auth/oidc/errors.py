"""Errors for provider tokens. Each carries a fixed code and never the token or its values."""


class TokenRejected(Exception):
    """A token failed a check. `code` names which check, from a fixed set."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class KeysUnavailable(TokenRejected):
    """The provider's signing keys could not be fetched; nothing is accepted until they are."""

    def __init__(self) -> None:
        super().__init__("keys_unavailable")


class ProviderError(Exception):
    """A provider's metadata is missing, unreachable or unsafe to use. Raised at startup."""
