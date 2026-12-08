"""Operator commands for people, services, roles and sessions (M32).

    python -m gawe.admin invite --tenant acme --email ann@acme.example --role admin
    python -m gawe.admin link --tenant acme --email ann@acme.example --issuer URL --subject ID
    python -m gawe.admin disable | enable --tenant acme --email ann@acme.example
    python -m gawe.admin roles --tenant acme --email ann@acme.example [--add R] [--remove R]
    python -m gawe.admin add-service --tenant acme --issuer URL --subject ID --client ID --name N
    python -m gawe.admin sessions --tenant acme --email ann@acme.example
    python -m gawe.admin prune [--days 30]
    python -m gawe.admin check

They use the owner's database login (GAWE_DATABASE_URL, or GAWE_DB_* as for migrations). Each
command that writes prints the database and tenant it will change and asks first; `--yes` skips
the question.

invite, roles, disable and enable are recorded as people changes (M33) and refuse to leave the
tenant without a governing pair, an active admin and a different active security_admin.
`--allow-no-governing-pair` lets them, for a tenant's first setup and for recovery.
"""

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TextIO

from sqlalchemy import Engine
from sqlalchemy.engine import make_url

from gawe.admin import commands
from gawe.db.session import database_url, make_engine

_WRITES = {"invite", "link", "disable", "enable", "roles", "add-service", "prune"}


def _since(value: str) -> datetime:
    try:
        result = datetime.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("since must be an ISO date/time") from None
    return result if result.tzinfo is not None else result.replace(tzinfo=UTC)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m gawe.admin", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="command", required=True)

    def person(name: str, help_text: str) -> argparse.ArgumentParser:
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--tenant", required=True, help="tenant id or name")
        cmd.add_argument("--email", required=True)
        cmd.add_argument("--yes", action="store_true", help="don't ask before writing")
        return cmd

    invite = person("invite", "invite a person (or re-invite one who isn't linked)")
    invite.add_argument("--role", action="append", default=[], help="repeat for several")
    invite.add_argument("--name", help="display name")
    link = person("link", "link a person to a provider account by its user ID")
    link.add_argument("--issuer", required=True)
    link.add_argument("--subject", required=True)
    disable = person("disable", "disable a person and revoke their sessions")
    enable = person("enable", "enable a person again")
    roles = person("roles", "show, add or remove a person's roles")
    roles.add_argument("--add", action="append", default=[])
    roles.add_argument("--remove", action="append", default=[])
    for cmd in (invite, disable, enable, roles):
        cmd.add_argument(
            "--allow-no-governing-pair",
            action="store_true",
            help="allow leaving the tenant without an active admin and a different active "
            "security_admin (first setup, recovery)",
        )
    sessions = sub.add_parser("sessions", help="list a person's open sessions")
    sessions.add_argument("--tenant", required=True)
    sessions.add_argument("--email", required=True)
    svc = sub.add_parser("add-service", help="register a script's client-credentials identity")
    svc.add_argument("--tenant", required=True)
    svc.add_argument("--issuer", required=True)
    svc.add_argument("--subject", required=True, help="the token's sub for this client")
    svc.add_argument("--client", required=True, help="the client id the token must carry")
    svc.add_argument("--name", required=True)
    svc.add_argument("--role", action="append", default=[])
    svc.add_argument("--yes", action="store_true")
    prune = sub.add_parser("prune", help="delete old sign-in requests and ended sessions")
    prune.add_argument("--days", type=int, default=30)
    prune.add_argument("--yes", action="store_true")
    coverage = sub.add_parser(
        "coverage", help="document attempts and confirmed ratings over visible contracts"
    )
    coverage.add_argument(
        "--tenant", help="tenant id or name; required when there is more than one tenant"
    )
    coverage.add_argument("--since", type=_since, help="ISO date/time; UTC when no offset is given")
    sub.add_parser("check", help="list rows that break the identity rules")
    return p


def _confirm(engine: Engine, args: argparse.Namespace, out: TextIO, ask: TextIO) -> bool:
    url = make_url(str(engine.url))
    target = f"database {url.database} on {url.host}:{url.port}"
    tenant = f", tenant {args.tenant}" if getattr(args, "tenant", None) else ""
    print(f"{args.command}: {target}{tenant}", file=out)
    if args.yes:
        return True
    print("Go ahead? [y/N] ", end="", file=out, flush=True)
    return ask.readline().strip().lower() in {"y", "yes"}


def run(
    argv: Sequence[str],
    *,
    engine: Engine | None = None,
    out: TextIO = sys.stdout,
    ask: TextIO = sys.stdin,
) -> int:
    args = _parser().parse_args(argv)
    engine = engine or make_engine(database_url())
    if args.command in _WRITES and not _confirm(engine, args, out, ask):
        print("nothing changed", file=out)
        return 1
    try:
        return _dispatch(engine, args, out)
    except commands.AdminError as exc:
        print(f"refused: {exc}", file=out)
        return 2


def _dispatch(engine: Engine, args: argparse.Namespace, out: TextIO) -> int:
    c = args.command
    if c == "coverage":
        from gawe.admin.coverage import command

        command(engine, args.tenant, args.since, out)
    elif c == "invite":
        user = commands.invite(
            engine,
            args.tenant,
            args.email,
            roles=args.role,
            display_name=args.name,
            allow_no_governing_pair=args.allow_no_governing_pair,
        )
        print(f"invited {args.email} (user {user})", file=out)
    elif c == "link":
        commands.link(engine, args.tenant, args.email, issuer=args.issuer, subject=args.subject)
        print(f"linked {args.email}", file=out)
    elif c == "disable":
        revoked = commands.disable(
            engine, args.tenant, args.email, allow_no_governing_pair=args.allow_no_governing_pair
        )
        print(f"disabled {args.email}; {revoked} session(s) revoked", file=out)
    elif c == "enable":
        status = commands.enable(
            engine, args.tenant, args.email, allow_no_governing_pair=args.allow_no_governing_pair
        )
        print(f"{args.email} is now {status}", file=out)
    elif c == "roles":
        roles = commands.change_roles(
            engine,
            args.tenant,
            args.email,
            add=args.add,
            remove=args.remove,
            allow_no_governing_pair=args.allow_no_governing_pair,
        )
        print(f"{args.email}: {', '.join(roles) or '(no roles)'}", file=out)
    elif c == "add-service":
        user = commands.add_service(
            engine,
            args.tenant,
            issuer=args.issuer,
            subject=args.subject,
            client_id=args.client,
            display_name=args.name,
            roles=args.role,
        )
        print(f"registered service {args.name} (user {user})", file=out)
    elif c == "sessions":
        for created, used, expires in commands.open_sessions(engine, args.tenant, args.email):
            print(
                f"opened {created:%Y-%m-%d %H:%M}, used {used:%H:%M}, ends {expires:%H:%M}",
                file=out,
            )
    elif c == "prune":
        sign_ins, sessions = commands.prune(engine, older_than=timedelta(days=args.days))
        print(f"deleted {sign_ins} sign-in request(s) and {sessions} session(s)", file=out)
    elif c == "check":
        problems = commands.integrity_problems(engine)
        for line in problems:
            print(line, file=out)
        print(f"{len(problems)} problem(s)", file=out)
        return 1 if problems else 0
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
