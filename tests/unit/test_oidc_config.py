"""M32 S4: the provider file's startup checks (D4), connecting to providers, and PKCE."""

from typing import Any

import pytest

pytest.importorskip("jwt")
pytest.importorskip("httpx")

from tests.oidc_issuer import CLIENT_ID, ISSUER, TestIssuer  # noqa: E402

from gawe.auth.flow import code_challenge  # noqa: E402
from gawe.auth.oidc.errors import ProviderError  # noqa: E402
from gawe.auth.oidc.machine import MachineProfile  # noqa: E402
from gawe.auth.providers import connect, parse_providers  # noqa: E402

TENANT = "00000000-0000-0000-0000-0000000000a1"
OTHER = "00000000-0000-0000-0000-0000000000b2"
ENV = {"KC_SECRET": "s3cret-value", "OTHER_SECRET": "another"}


def entry(**overrides: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "name": "keycloak",
        "display_name": "Keycloak",
        "issuer": ISSUER,
        "client_id": CLIENT_ID,
        "client_secret_env": "KC_SECRET",
        "redirect_uri": "https://gawe.example.test/auth/callback/keycloak",
        "tenant_id": TENANT,
    }
    item.update(overrides)
    return {k: v for k, v in item.items() if v is not None}


def second(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "okta",
        "issuer": "https://acme.okta.example/oauth2/aus1",
        "client_secret_env": "OTHER_SECRET",
        "redirect_uri": "https://gawe.example.test/auth/callback/okta",
        "tenant_id": OTHER,
    }
    return entry(**(base | overrides))


def parse(*items: dict[str, Any], env: dict[str, str] = ENV) -> Any:
    return parse_providers({"providers": list(items)}, env)


def test_a_valid_file() -> None:
    (one, two) = parse(
        entry(machine_profile="keycloak", api_audience="gawe-api"),
        second(machine_profile="okta", api_audience="api://gawe"),
    )
    assert one.client_secret == "s3cret-value" and one.machine_profile is MachineProfile.KEYCLOAK
    assert one.token_auth == "client_secret_basic" and one.trusted_audiences == frozenset()
    assert two.machine_profile is MachineProfile.OKTA


def test_signing_refused_people_out_is_off_unless_the_file_opts_in() -> None:
    (off, on) = parse(entry(), second(refused_return_uri="https://gawe.example.test/login/refused"))
    assert off.refused_return_uri is None
    assert on.refused_return_uri == "https://gawe.example.test/login/refused"


def test_the_secret_is_never_in_the_repr() -> None:
    (one,) = parse(entry())
    assert "s3cret-value" not in repr(one) and "s3cret-value" not in str(one)


@pytest.mark.parametrize(
    ("items", "message"),
    [
        ([entry(extra=1)], "unknown provider settings"),
        ([entry(name="Key Cloak")], "lowercase"),
        ([entry(tenant_id=None)], "missing"),
        ([entry(tenant_id="acme")], "not a UUID"),
        ([entry(issuer="http://idp.example.test")], "https"),
        ([entry(redirect_uri="https://gawe.example.test/auth/callback/other")], "must end"),
        ([entry(redirect_uri="https://gawe.example.test/auth/callback/keycloak?x=1")], "query"),
        ([entry(client_secret_env="UNSET_SECRET")], "is not set"),
        ([entry(client_secret_env="lower")], "environment variable"),
        ([entry(machine_profile="saml")], "machine_profile must be"),
        ([entry(machine_profile="rfc9068")], "api_audience"),
        ([entry(api_audience="gawe-api")], "needs a machine_profile"),
        ([entry(token_auth="private_key_jwt")], "token_auth"),
        ([entry(trusted_audiences="gawe-api")], "trusted_audiences"),
        ([entry(refused_return_uri="http://gawe.example.test/login/refused")], "https"),
        ([entry(refused_return_uri="")], "refused_return_uri must be text"),
        # Okta's org authorization server issues tokens for Okta only.
        (
            [entry(issuer="https://acme.okta.example", machine_profile="okta", api_audience="a")],
            "custom authorization server",
        ),
        ([entry(), second(name="keycloak", redirect_uri=entry()["redirect_uri"])], "share a name"),
        ([entry(), second(issuer=ISSUER)], "share a issuer"),
        ([entry(), second(tenant_id=TENANT)], "share a tenant"),
    ],
)
def test_refused_at_startup(items: list[dict[str, Any]], message: str) -> None:
    with pytest.raises(ProviderError, match=message):
        parse(*items)


def test_the_file_shape() -> None:
    shapes: list[Any] = [
        {},
        {"providers": []},
        {"providers": [1]},
        [entry()],
        {"providers": [], "x": 1},
    ]
    for data in shapes:
        with pytest.raises(ProviderError):
            parse_providers(data, ENV)


def test_a_callback_address_shared_by_two_providers_is_refused() -> None:
    # Same address means the last segment can't match both names, so it's refused either way.
    with pytest.raises(ProviderError):
        parse(entry(), second(redirect_uri=entry()["redirect_uri"]))


def test_connect_reads_and_checks_each_discovery_document() -> None:
    idp = TestIssuer()
    (config,) = parse(entry())
    providers = connect([config], idp.client())
    assert providers["keycloak"].metadata.iss_in_response is True
    assert providers["keycloak"].metadata.token_endpoint == f"{ISSUER}/token"


@pytest.mark.parametrize(
    "override",
    [
        {"issuer": ISSUER + "/"},  # differs by one character
        {"code_challenge_methods_supported": ["plain"]},  # no S256
        {"id_token_signing_alg_values_supported": ["HS256"]},
    ],
)
def test_connect_refuses_a_bad_discovery_document(override: dict[str, Any]) -> None:
    idp = TestIssuer()
    idp.metadata_overrides = override
    (config,) = parse(entry())
    with pytest.raises(ProviderError, match="keycloak"):
        connect([config], idp.client())


def test_pkce_challenge_matches_rfc_7636() -> None:
    # RFC 7636 appendix B.
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert code_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


# -- the API's startup settings ----------------------------------------------------------


def _memory_api_env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from gawe.demo import __main__ as launcher
    from gawe.demo import companies

    companies.write_tokens(tmp_path)
    env = launcher.api_env({}, store="memory", tokens_dir=tmp_path, systems_dir=tmp_path / "s")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GAWE_MAINTENANCE_INTERVAL_SECONDS", "300")
    monkeypatch.setenv("GAWE_VERIFICATION_DEADLINE_SECONDS", "600")


@pytest.mark.parametrize(
    ("auth", "message"),
    [("oidc", "needs GAWE_STORE=postgres"), ("saml", "GAWE_AUTH must be")],
)
def test_the_api_refuses_oidc_on_memory_and_unknown_modes(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, auth: str, message: str
) -> None:
    from gawe.api.main import ConfigError, create_app_from_env

    _memory_api_env(tmp_path, monkeypatch)
    monkeypatch.setenv("GAWE_AUTH", auth)
    with pytest.raises(ConfigError, match=message):
        create_app_from_env()


def test_token_mode_is_the_default(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    from gawe.api.main import create_app_from_env

    _memory_api_env(tmp_path, monkeypatch)
    monkeypatch.delenv("GAWE_AUTH", raising=False)
    http = TestClient(create_app_from_env())
    assert http.get("/v1/auth/providers").status_code == 404  # no sign-in routes
    assert http.get("/v1/me").status_code == 401  # tokens still required
