"""M32 S2: discovery checks, the key cache, and sorting Bearer values (design D2, D4, D6)."""

import httpx
import pytest
from tests.oidc_issuer import CLIENT_ID, NONCE, TestIssuer

from gawe.auth.bearer import BearerKind, classify, new_session_token
from gawe.auth.oidc import KeysUnavailable, ProviderError, TokenRejected
from gawe.auth.oidc.discovery import check_url, fetch_metadata, parse_metadata
from gawe.auth.oidc.id_tokens import IdTokenExpectation, check_id_token, nonce_hash
from gawe.auth.oidc.keys import KeyCache

# -- discovery ----------------------------------------------------------------------------


def test_metadata_is_read_and_checked() -> None:
    issuer = TestIssuer()
    meta = fetch_metadata(issuer.client(), issuer.issuer)
    assert meta.issuer == issuer.issuer
    assert meta.id_token_algorithms == ("RS256", "PS256", "ES256")  # HS256 dropped
    assert meta.iss_in_response is True
    assert meta.end_session_endpoint == f"{issuer.issuer}/logout"


@pytest.mark.parametrize(
    "value", [None, "http://idp.example.test/logout", "javascript:alert(1)", "", 7]
)
def test_a_missing_or_unsafe_sign_out_address_is_dropped_not_refused(value: object) -> None:
    # Sign-in doesn't depend on it, so the provider still loads; the page just offers no link.
    issuer = TestIssuer()
    document = issuer.discovery()
    if value is None:
        del document["end_session_endpoint"]
    else:
        document["end_session_endpoint"] = value
    assert parse_metadata(document, issuer.issuer).end_session_endpoint is None


def test_an_issuer_differing_by_a_slash_is_refused() -> None:
    issuer = TestIssuer()
    with pytest.raises(ProviderError, match="issuer differs"):
        parse_metadata(issuer.discovery(), issuer.issuer + "/")


def test_pkce_methods_without_s256_are_refused() -> None:
    issuer = TestIssuer()
    issuer.metadata_overrides["code_challenge_methods_supported"] = ["plain"]
    with pytest.raises(ProviderError, match="S256"):
        fetch_metadata(issuer.client(), issuer.issuer)


def test_unlisted_pkce_methods_are_allowed() -> None:
    issuer = TestIssuer()
    issuer.metadata_overrides["code_challenge_methods_supported"] = None
    doc = {k: v for k, v in issuer.discovery().items() if v is not None}
    parse_metadata(doc, issuer.issuer)


def test_only_hmac_id_tokens_are_refused() -> None:
    issuer = TestIssuer()
    issuer.metadata_overrides["id_token_signing_alg_values_supported"] = ["HS256", "none"]
    with pytest.raises(ProviderError, match="no algorithm"):
        fetch_metadata(issuer.client(), issuer.issuer)


def test_no_iss_parameter_support_is_read_as_false() -> None:
    issuer = TestIssuer()
    issuer.metadata_overrides["authorization_response_iss_parameter_supported"] = "yes"
    assert fetch_metadata(issuer.client(), issuer.issuer).iss_in_response is False


def test_plain_http_endpoints_are_refused_except_on_this_machine() -> None:
    with pytest.raises(ProviderError, match="https"):
        check_url("http://idp.example.test/token", "the token endpoint")
    check_url("http://localhost:8080/realms/gawe", "the issuer")
    with pytest.raises(ProviderError):
        check_url("https://user:pw@idp.example.test/", "the issuer")


def test_an_unreachable_provider_is_a_provider_error() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    client = httpx.Client(transport=httpx.MockTransport(fail))
    with pytest.raises(ProviderError, match="unreachable"):
        fetch_metadata(client, "https://idp.example.test")


# -- keys ---------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _check(issuer: TestIssuer, keys: KeyCache, kid: str | None = None) -> None:
    expected = IdTokenExpectation(
        issuer=issuer.issuer,
        client_id=CLIENT_ID,
        nonce_sha256=nonce_hash(NONCE),
        algorithms=("RS256", "ES256"),
    )
    check_id_token(issuer.sign(issuer.id_claims(), kid=kid), expected, keys)


def test_keys_are_fetched_once_and_reused() -> None:
    issuer, clock = TestIssuer(), Clock()
    keys = issuer.key_cache(clock)
    for _ in range(3):
        _check(issuer, keys)
    assert issuer.jwks_fetches == 1


def test_a_rotated_key_is_fetched_when_first_seen() -> None:
    issuer, clock = TestIssuer(), Clock()
    keys = issuer.key_cache(clock)
    _check(issuer, keys)
    new_kid = issuer.rotate()
    clock.now += 61
    _check(issuer, keys, kid=new_kid)
    assert issuer.jwks_fetches == 2


def test_unknown_kids_refetch_at_most_once_a_minute() -> None:
    issuer, clock = TestIssuer(), Clock()
    keys = issuer.key_cache(clock)
    _check(issuer, keys)
    for _ in range(20):
        with pytest.raises(TokenRejected, match="unknown_key"):
            keys.key_for("made-up", "RS256")
    assert issuer.jwks_fetches == 1
    clock.now += 60
    with pytest.raises(TokenRejected):
        keys.key_for("made-up", "RS256")
    assert issuer.jwks_fetches == 2


def test_a_withdrawn_key_stops_working_within_the_hour() -> None:
    issuer, clock = TestIssuer(), Clock()
    keys = issuer.key_cache(clock)
    _check(issuer, keys, kid="rsa-1")
    issuer.rotate()  # rsa-1 withdrawn
    keys.key_for("rsa-1", "RS256")  # still cached
    clock.now += 3600
    with pytest.raises(TokenRejected, match="unknown_key"):
        keys.key_for("rsa-1", "RS256")


def test_unreachable_keys_refuse_everything() -> None:
    def fetch() -> dict[str, object]:
        raise KeysUnavailable()

    with pytest.raises(KeysUnavailable):
        KeyCache(fetch).key_for("rsa-1", "RS256")


def test_private_or_symmetric_keys_in_the_set_are_ignored() -> None:
    def fetch() -> dict[str, object]:
        return {"keys": [{"kid": "k", "kty": "oct", "k": "c2VjcmV0"}]}

    with pytest.raises(TokenRejected, match="unknown_key"):
        KeyCache(fetch).key_for("k", "RS256")


def test_a_key_marked_for_another_algorithm_is_refused() -> None:
    issuer = TestIssuer()
    jwks = issuer.jwks()
    for key in jwks["keys"]:
        key["alg"] = "PS256"
    with pytest.raises(TokenRejected, match="unknown_key"):
        KeyCache(lambda: jwks).key_for("rsa-1", "RS256")


# -- Bearer dispatch ------------------------------------------------------------------------


def test_session_tokens_are_recognised() -> None:
    token = new_session_token()
    assert token.startswith("gs_") and len(token) == 46
    assert classify(token) is BearerKind.SESSION


def test_three_part_values_go_to_the_profiles() -> None:
    assert classify(TestIssuer().sign({"sub": "x"})) is BearerKind.JWT


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "gs_short",
        "gs_" + "a" * 44,
        new_session_token() + "\n",
        "a.b.c.d.e",  # encrypted
        "opaque-provider-token",
        "a..c",
        "x" * 20_000,
        "a.b.c\n",
    ],
)
def test_everything_else_is_invalid(value: str | None) -> None:
    assert classify(value) is BearerKind.INVALID


def test_a_gs_value_never_goes_to_the_profiles() -> None:
    # Even one shaped like a JWT: the prefix decides.
    assert classify("gs_x.y.z") is BearerKind.INVALID
