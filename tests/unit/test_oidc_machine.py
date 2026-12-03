"""M32 S2: machine-token profiles (design D7). A profile returns (issuer, subject, client); the
registration check that turns that into a service comes in S3 and S4."""

import time

import pytest
from tests.oidc_issuer import API_AUDIENCE, CLIENT_ID, DROP, TestIssuer

from gawe.auth.oidc import TokenRejected
from gawe.auth.oidc.machine import (
    PROVISIONAL,
    MachineExpectation,
    MachineProfile,
    check_machine_token,
)

OKTA_ISSUER = "https://acme.okta.example.test/oauth2/aus1abc"


def check(issuer: TestIssuer, token: str, profile: MachineProfile):  # type: ignore[no-untyped-def]
    expected = MachineExpectation(issuer=issuer.issuer, api_audience=API_AUDIENCE, profile=profile)
    return check_machine_token(token, expected, issuer.key_cache())


def rejected(issuer: TestIssuer, token: str, profile: MachineProfile, code: str) -> None:
    with pytest.raises(TokenRejected) as info:
        check(issuer, token, profile)
    assert info.value.code == code


def rfc9068(issuer: TestIssuer, **claims: object) -> str:
    body = issuer.access_claims(**{"client_id": "script-1", "jti": "j-1", **claims})
    return issuer.sign(body, headers={"typ": "at+jwt"})


def keycloak(issuer: TestIssuer, **claims: object) -> str:
    return issuer.sign(issuer.access_claims(**{"azp": "script-1", "typ": "Bearer", **claims}))


def entra(issuer: TestIssuer, **claims: object) -> str:
    body = {"azp": "script-1", "ver": "2.0", "idtyp": "app", **claims}
    return issuer.sign(issuer.access_claims(**body))


@pytest.fixture
def issuer() -> TestIssuer:
    return TestIssuer()


def test_only_okta_is_still_provisional() -> None:
    # Keycloak was confirmed against real tokens in S6 (tests/live/test_oidc_keycloak.py).
    assert {MachineProfile.OKTA} == PROVISIONAL


# -- each profile accepts its own tokens -------------------------------------------------


def test_rfc9068_token_is_accepted(issuer: TestIssuer) -> None:
    claims = check(issuer, rfc9068(issuer), MachineProfile.RFC9068)
    assert (claims.issuer, claims.subject, claims.client_id) == (issuer.issuer, "svc-1", "script-1")


def test_rfc9068_accepts_the_media_type_spelling(issuer: TestIssuer) -> None:
    body = issuer.access_claims(client_id="script-1", jti="j-1")
    check(issuer, issuer.sign(body, headers={"typ": "application/at+jwt"}), MachineProfile.RFC9068)


def test_keycloak_token_is_accepted(issuer: TestIssuer) -> None:
    assert check(issuer, keycloak(issuer), MachineProfile.KEYCLOAK).client_id == "script-1"


def test_entra_app_token_is_accepted(issuer: TestIssuer) -> None:
    assert check(issuer, entra(issuer), MachineProfile.ENTRA).client_id == "script-1"


def test_okta_custom_server_token_is_accepted() -> None:
    okta = TestIssuer(OKTA_ISSUER)
    token = okta.sign(okta.access_claims(cid="script-1"))
    assert check(okta, token, MachineProfile.OKTA).client_id == "script-1"


# -- timing: no age limit, unlike ID tokens --------------------------------------------


def test_a_token_issued_50_minutes_ago_with_10_left_is_accepted(issuer: TestIssuer) -> None:
    now = int(time.time())
    check(issuer, keycloak(issuer, iat=now - 3000, exp=now + 600), MachineProfile.KEYCLOAK)


def test_iat_in_the_future_is_refused(issuer: TestIssuer) -> None:
    token = keycloak(issuer, iat=int(time.time()) + 300)
    rejected(issuer, token, MachineProfile.KEYCLOAK, "not_yet_valid")


def test_expired_is_refused(issuer: TestIssuer) -> None:
    now = int(time.time())
    rejected(
        issuer, keycloak(issuer, iat=now - 7200, exp=now - 120), MachineProfile.KEYCLOAK, "expired"
    )


@pytest.mark.parametrize("claim", ["exp", "iat", "sub", "aud", "iss"])
def test_base_claims_missing_are_refused(issuer: TestIssuer, claim: str) -> None:
    rejected(issuer, keycloak(issuer, **{claim: DROP}), MachineProfile.KEYCLOAK, "missing_claim")


# -- type markers and profile claims ----------------------------------------------------


@pytest.mark.parametrize("claim", ["client_id", "jti"])
def test_rfc9068_claims_missing_are_refused(issuer: TestIssuer, claim: str) -> None:
    rejected(issuer, rfc9068(issuer, **{claim: DROP}), MachineProfile.RFC9068, "missing_claim")


def test_rfc9068_needs_its_type(issuer: TestIssuer) -> None:
    body = issuer.access_claims(client_id="script-1", jti="j-1")
    rejected(issuer, issuer.sign(body), MachineProfile.RFC9068, "type")
    rejected(issuer, issuer.sign(body, headers={"typ": "JWT"}), MachineProfile.RFC9068, "type")


def test_an_at_jwt_header_is_refused_by_the_plain_jwt_profiles(issuer: TestIssuer) -> None:
    # Even with every Keycloak claim present, the header type decides. The reverse direction
    # (at+jwt refused as an ID token) is in the ID-token tests.
    body = issuer.access_claims(azp="script-1", typ="Bearer")
    rejected(issuer, issuer.sign(body, headers={"typ": "at+jwt"}), MachineProfile.KEYCLOAK, "type")


def test_keycloak_id_token_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, keycloak(issuer, typ="ID"), MachineProfile.KEYCLOAK, "type")


def test_keycloak_needs_azp(issuer: TestIssuer) -> None:
    rejected(issuer, keycloak(issuer, azp=DROP), MachineProfile.KEYCLOAK, "missing_claim")


def test_entra_user_token_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, entra(issuer, idtyp="user"), MachineProfile.ENTRA, "not_a_service")
    rejected(issuer, entra(issuer, scp="read"), MachineProfile.ENTRA, "not_a_service")


def test_entra_needs_v2_tokens(issuer: TestIssuer) -> None:
    rejected(issuer, entra(issuer, ver="1.0"), MachineProfile.ENTRA, "type")


def test_entra_without_idtyp_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, entra(issuer, idtyp=DROP), MachineProfile.ENTRA, "missing_claim")


def test_okta_org_server_is_refused() -> None:
    org = TestIssuer("https://acme.okta.example.test")
    rejected(org, org.sign(org.access_claims(cid="script-1")), MachineProfile.OKTA, "profile")


def test_okta_needs_cid() -> None:
    okta = TestIssuer(OKTA_ISSUER)
    rejected(okta, okta.sign(okta.access_claims()), MachineProfile.OKTA, "missing_claim")


# -- audience, issuer, ID tokens --------------------------------------------------------


def test_an_id_token_sent_as_bearer_is_refused(issuer: TestIssuer) -> None:
    # Its audience is the UI's client, never the API.
    id_token = issuer.sign(issuer.id_claims(typ="Bearer", azp=CLIENT_ID))
    for profile in MachineProfile:
        if profile is MachineProfile.OKTA:
            continue
        with pytest.raises(TokenRejected):
            check(issuer, id_token, profile)


def test_the_wrong_audience_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, keycloak(issuer, aud="other-api"), MachineProfile.KEYCLOAK, "audience")


def test_the_wrong_issuer_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, keycloak(issuer, iss="https://evil.test"), MachineProfile.KEYCLOAK, "issuer")


def test_hmac_with_the_public_key_is_refused(issuer: TestIssuer) -> None:
    body = issuer.access_claims(azp="script-1", typ="Bearer")
    token = issuer.sign_raw({"alg": "HS256", "kid": "rsa-1"}, body, issuer.public_pem())
    rejected(issuer, token, MachineProfile.KEYCLOAK, "algorithm")


def test_an_empty_client_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, keycloak(issuer, azp=""), MachineProfile.KEYCLOAK, "client")
