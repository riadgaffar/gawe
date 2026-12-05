"""M32 S2: the ID-token profile (design D6). Every check is tested through GAWE's function, not
the library, so the rules hold whatever PyJWT's defaults are."""

import time

import pytest
from tests.oidc_issuer import CLIENT_ID, DROP, NONCE, TestIssuer

from gawe.auth.oidc import TokenRejected
from gawe.auth.oidc.id_tokens import IdTokenExpectation, check_id_token, nonce_hash


@pytest.fixture
def issuer() -> TestIssuer:
    return TestIssuer()


def expect(issuer: TestIssuer, **kw: object) -> IdTokenExpectation:
    values: dict[str, object] = {
        "issuer": issuer.issuer,
        "client_id": CLIENT_ID,
        "nonce_sha256": nonce_hash(NONCE),
        "algorithms": ("RS256", "PS256", "ES256"),
    }
    values.update(kw)
    return IdTokenExpectation(**values)  # type: ignore[arg-type]


def check(issuer: TestIssuer, token: str, **kw: object):  # type: ignore[no-untyped-def]
    return check_id_token(token, expect(issuer, **kw), issuer.key_cache())


def rejected(issuer: TestIssuer, token: str, code: str, **kw: object) -> None:
    with pytest.raises(TokenRejected) as info:
        check(issuer, token, **kw)
    assert info.value.code == code


# -- accepted -----------------------------------------------------------------------------


@pytest.mark.parametrize("alg", ["RS256", "PS256", "ES256"])
def test_a_good_token_is_accepted_with_each_allowed_algorithm(issuer: TestIssuer, alg: str) -> None:
    claims = check(issuer, issuer.sign(issuer.id_claims(), alg=alg))
    assert (claims.issuer, claims.subject) == (issuer.issuer, "person-1")
    assert claims.email == "ann@example.test" and claims.email_verified is True


def test_azp_absent_is_accepted(issuer: TestIssuer) -> None:
    check(issuer, issuer.sign(issuer.id_claims(azp=DROP)))


def test_azp_naming_the_client_is_accepted(issuer: TestIssuer) -> None:
    check(issuer, issuer.sign(issuer.id_claims(azp=CLIENT_ID)))


def test_an_extra_trusted_audience_is_accepted(issuer: TestIssuer) -> None:
    token = issuer.sign(issuer.id_claims(aud=[CLIENT_ID, "partner"]))
    check(issuer, token, trusted_audiences=frozenset({"partner"}))


def test_header_typ_jwt_or_absent_is_accepted(issuer: TestIssuer) -> None:
    check(issuer, issuer.sign(issuer.id_claims(), headers={"typ": "JWT"}))


def test_email_verified_as_a_string_does_not_count(issuer: TestIssuer) -> None:
    claims = check(issuer, issuer.sign(issuer.id_claims(email_verified="true")))
    assert claims.email_verified is False


# -- the name (M36 D1) --------------------------------------------------------------------


def test_no_name_claim_gives_no_name_and_no_problem(issuer: TestIssuer) -> None:
    claims = check(issuer, issuer.sign(issuer.id_claims()))
    assert (claims.name, claims.name_problem) == (None, None)


def test_a_valid_name_is_cleaned_and_kept(issuer: TestIssuer) -> None:
    claims = check(issuer, issuer.sign(issuer.id_claims(name="  Ann   Example ")))
    assert (claims.name, claims.name_problem) == ("Ann Example", None)


@pytest.mark.parametrize(
    ("value", "problem"),
    [(None, "not_text"), (["Ann"], "not_text"), ("Ann\u202eX", "control_character"), ("", "empty")],
)
def test_a_bad_name_is_dropped_with_its_reason_and_the_token_still_passes(
    issuer: TestIssuer, value: object, problem: str
) -> None:
    claims = check(issuer, issuer.sign(issuer.id_claims(name=value)))
    assert (claims.name, claims.name_problem) == (None, problem)
    assert claims.subject == "person-1"


# -- header and signature -----------------------------------------------------------------


def test_a_bad_signature_is_refused(issuer: TestIssuer) -> None:
    token = issuer.sign(issuer.id_claims())
    head, body, sig = token.split(".")
    other = issuer.sign(issuer.id_claims(sub="person-2")).split(".")[1]
    rejected(issuer, f"{head}.{other}.{sig}", "signature")


def test_alg_none_is_refused(issuer: TestIssuer) -> None:
    token = issuer.sign_raw({"alg": "none", "kid": "rsa-1"}, issuer.id_claims(), b"")
    rejected(issuer, token, "algorithm")


def test_hmac_signed_with_the_public_key_is_refused(issuer: TestIssuer) -> None:
    token = issuer.sign_raw(
        {"alg": "HS256", "kid": "rsa-1"}, issuer.id_claims(), issuer.public_pem()
    )
    rejected(issuer, token, "algorithm")


def test_an_algorithm_the_provider_does_not_list_is_refused(issuer: TestIssuer) -> None:
    rejected(
        issuer, issuer.sign(issuer.id_claims(), alg="PS256"), "algorithm", algorithms=("RS256",)
    )


def test_an_unknown_kid_is_refused(issuer: TestIssuer) -> None:
    token = issuer.sign(issuer.id_claims(), headers={"kid": "nobody"})
    rejected(issuer, token, "unknown_key")


def test_a_key_of_the_wrong_type_for_the_algorithm_is_refused(issuer: TestIssuer) -> None:
    token = issuer.sign(issuer.id_claims(), alg="ES256", headers={"kid": "rsa-1"})
    rejected(issuer, token, "unknown_key")


def test_a_header_pointing_at_another_key_is_refused(issuer: TestIssuer) -> None:
    token = issuer.sign(issuer.id_claims(), headers={"jku": "https://evil.test/keys"})
    rejected(issuer, token, "format")


def test_an_access_token_type_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(), headers={"typ": "at+jwt"}), "type")


def test_an_encrypted_or_malformed_token_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, "a.b.c.d.e", "format")
    rejected(issuer, "not-a-token", "format")


# -- missing claims -----------------------------------------------------------------------


@pytest.mark.parametrize("claim", ["iss", "sub", "aud", "exp", "iat", "nonce"])
def test_each_required_claim_missing_is_refused(issuer: TestIssuer, claim: str) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(**{claim: DROP})), "missing_claim")


# -- wrong values -------------------------------------------------------------------------


def test_the_wrong_issuer_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(iss=issuer.issuer + "/")), "issuer")


def test_an_audience_without_the_client_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(aud="someone-else")), "audience")


def test_an_extra_untrusted_audience_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(aud=[CLIENT_ID, "stranger"])), "audience")


def test_azp_naming_another_client_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(azp="other-client")), "authorized_party")


def test_an_expired_token_is_refused(issuer: TestIssuer) -> None:
    now = int(time.time())
    rejected(issuer, issuer.sign(issuer.id_claims(exp=now - 120, iat=now - 300)), "expired")


def test_nbf_in_the_future_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(nbf=int(time.time()) + 300)), "not_yet_valid")


def test_iat_too_far_in_the_future_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(iat=int(time.time()) + 300)), "not_yet_valid")


def test_iat_older_than_ten_minutes_is_refused(issuer: TestIssuer) -> None:
    now = int(time.time())
    rejected(issuer, issuer.sign(issuer.id_claims(iat=now - 900, exp=now + 300)), "issued_at")


def test_the_wrong_nonce_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(nonce="replayed")), "nonce")


def test_an_empty_subject_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(sub="")), "subject")


def test_a_subject_over_255_characters_is_refused(issuer: TestIssuer) -> None:
    rejected(issuer, issuer.sign(issuer.id_claims(sub="x" * 256)), "subject")
