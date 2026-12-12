"""`make oidc-dev`: try OIDC sign-in locally against the Keycloak test realm (M32, design D9).

1. Starts Keycloak (`docker compose --profile oidc up -d keycloak`) and waits for the realm.
2. Checks the database it will change: the one `GAWE_DATABASE_URL` (or `GAWE_DB_*`) names. It
   prints which one, needs the latest migration, and asks first (`--yes` skips the question). It
   doesn't check that the database is local: point it only at a development database. It never
   migrates anything itself.
3. Writes the provider file to .oidc-dev/providers.json (ignored by git).
4. Invites three of the realm's people and registers both script clients as services. Alice
   (alice@dev.test) is a case manager and an admin, Bob (bob@dev.test) a legal reviewer and a
   security admin, so together they are the tenant's governing pair and the People page works:
   Alice can invite Carol (carol@dev.test, in the realm but not invited) and Bob approves. Fiona
   (fiona@dev.test) is a finance approver, so a run that waits on finance has someone other than
   the requester, the admin and the security admin to decide it. Safe
   to run again: a person already linked keeps their link and gets any of these roles they lack;
   services already registered are left as they are.
5. Prints the lines to add to .env. It never edits .env.

The realm's passwords and secrets are public test fixtures. They work wherever the realm is
imported; docker-compose.yml keeps this Keycloak on 127.0.0.1 (see keycloak/README.md).
"""

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import jwt
from sqlalchemy import text

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from gawe.admin import commands  # noqa: E402
from gawe.db.session import database_url, make_engine  # noqa: E402

REALM_FILE = ROOT / "keycloak" / "gawe-realm.json"
OUT_DIR = ROOT / ".oidc-dev"
ISSUER = "http://localhost:8080/realms/gawe"
CALLBACK = "http://localhost:3000/auth/callback/keycloak"
REFUSED = "http://localhost:3000/login/refused"  # the realm's post-logout redirect for gawe-ui
SECRET_ENV = "GAWE_OIDC_KEYCLOAK_SECRET"
PEOPLE = (
    ("alice@dev.test", ("case_manager", "admin")),
    ("bob@dev.test", ("legal_reviewer", "security_admin")),
    ("fiona@dev.test", ("finance_approver",)),
)
SCRIPTS = ("gawe-script-a", "gawe-script-b")


def client_secrets() -> dict[str, str]:
    realm = json.loads(REALM_FILE.read_text(encoding="utf-8"))
    return {c["clientId"]: c["secret"] for c in realm["clients"] if "secret" in c}


def start_keycloak(wait_seconds: float) -> None:
    import subprocess

    subprocess.run(
        ["docker", "compose", "--profile", "oidc", "up", "-d", "keycloak"], cwd=ROOT, check=True
    )
    deadline = time.monotonic() + wait_seconds
    url = f"{ISSUER}/.well-known/openid-configuration"
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    raise SystemExit(f"Keycloak didn't answer at {url} within {wait_seconds:.0f} seconds")


def service_subject(client: str, secret: str) -> str:
    """A script's service-account user ID: the `sub` of a token it gets for itself."""
    meta = httpx.get(f"{ISSUER}/.well-known/openid-configuration", timeout=10).json()
    response = httpx.post(
        meta["token_endpoint"],
        data={"grant_type": "client_credentials"},
        auth=(client, secret),
        timeout=10,
    )
    response.raise_for_status()
    claims = jwt.decode(response.json()["access_token"], options={"verify_signature": False})
    return str(claims["sub"])


def latest_migration() -> str:
    """The newest migration in this checkout: the people commands need all of them."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    head = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini"))).get_current_head()
    assert head is not None
    return head


def check_target(engine: Any, tenant: str, yes: bool) -> str:
    url = engine.url
    print(f"database {url.database} on {url.host}:{url.port}, tenant {tenant}")
    head = latest_migration()
    with engine.connect() as conn:
        has_version = conn.execute(text("SELECT to_regclass('alembic_version')")).scalar()
        current = (
            conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
            if has_version is not None
            else None
        )
        if current != head:
            raise SystemExit(
                f"this database is at migration {current or 'none'}, not {head}; "
                "run `make migrate` first"
            )
        tenant_id = commands.resolve_tenant(conn, tenant)
    if not yes:
        print("Invite the realm's people and register its scripts here? [y/N] ", end="", flush=True)
        if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
            raise SystemExit("nothing changed")
    return tenant_id


def registered(engine: Any, subject: str) -> bool:
    with engine.connect() as conn:
        return (
            conn.execute(
                text("SELECT 1 FROM user_identities WHERE issuer = :i AND subject = :s"),
                {"i": ISSUER, "s": subject},
            ).first()
            is not None
        )


def invite_people(engine: Any, tenant_id: str) -> list[str]:
    """Invites PEOPLE, or gives a person already linked the roles they lack. One line each."""
    lines = []
    for email, roles in PEOPLE:
        try:
            commands.invite(engine, tenant_id, email, roles=roles, allow_no_governing_pair=True)
            lines.append(f"invited {email} ({', '.join(roles)})")
        except commands.AdminError as exc:
            if "already linked" not in str(exc):
                lines.append(f"left {email} as is: {exc}")
                continue
            # Linked under an older run that gave fewer roles: add what's missing, keep the link.
            now = commands.change_roles(
                engine, tenant_id, email, add=roles, remove=(), allow_no_governing_pair=True
            )
            lines.append(f"left {email} linked; roles now {', '.join(now)}")
    return lines


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="make oidc-dev", description=__doc__.split("\n")[0])
    parser.add_argument("--tenant", default="dev-tenant", help="tenant id or name")
    parser.add_argument("--yes", action="store_true", help="don't ask before writing")
    parser.add_argument("--no-start", action="store_true", help="Keycloak is already running")
    parser.add_argument("--wait", type=float, default=120.0)
    args = parser.parse_args(argv)

    if not args.no_start:
        start_keycloak(args.wait)
    secrets = client_secrets()
    engine = make_engine(database_url())
    tenant_id = check_target(engine, args.tenant, args.yes)

    OUT_DIR.mkdir(exist_ok=True)
    providers = OUT_DIR / "providers.json"
    provider = {
        "name": "keycloak",
        "display_name": "Keycloak (local test realm)",
        "issuer": ISSUER,
        "client_id": "gawe-ui",
        "client_secret_env": SECRET_ENV,
        "redirect_uri": CALLBACK,
        "tenant_id": tenant_id,
        "machine_profile": "keycloak",
        "api_audience": "gawe-api",
        # A refused person is signed out of this Keycloak too: it holds no other apps (D8).
        "refused_return_uri": REFUSED,
    }
    providers.write_text(json.dumps({"providers": [provider]}, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {providers.relative_to(ROOT)}")

    for line in invite_people(engine, tenant_id):
        print(line)
    for client in SCRIPTS:
        subject = service_subject(client, secrets[client])
        if registered(engine, subject):
            print(f"left {client} as is: already registered")
            continue
        commands.add_service(
            engine,
            tenant_id,
            issuer=ISSUER,
            subject=subject,
            client_id=client,
            display_name=client,
            roles=["case_manager"],
        )
        print(f"registered {client} as a service")

    print("\nAdd these lines to .env (this script doesn't edit it), then restart `make api`:\n")
    print("GAWE_AUTH=oidc")
    print(f"GAWE_OIDC_PROVIDERS={providers}")
    print(f"{SECRET_ENV}={secrets['gawe-ui']}")
    print("\nThe sign-in page then shows 'Sign in with Keycloak (local test realm)'. The test")
    print("people's passwords are in keycloak/gawe-realm.json. Carol isn't invited: sign in as")
    print("alice and invite carol@dev.test on the People page, then approve it as bob. Remove")
    print("the lines to go back to token mode.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
