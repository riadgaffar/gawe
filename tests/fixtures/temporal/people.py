"""A scenario's tenant, its people, and the ways their authority changes (design D1).

The cast: a requester, two legal approvers, a finance approver, someone with no role (TA-R5),
two admins and two security admins (so the governing pair survives any one change). Each is
invited, then signs in over HTTP through the test issuer, which activates them.

Every change returns once its transaction has committed, and writes `authority.changed` to the
causal record only if the expected transition is there and the person's revision went up.
Person changes report the person's new `auth_revision`; a settings change reports the tenant's
new settings version, since it moves nobody's revision.
"""

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from gawe.admin import commands
from tests.fixtures.temporal import HarnessFault
from tests.fixtures.temporal.record import CausalRecord

if TYPE_CHECKING:
    from tests.fixtures.temporal.app import TemporalApp

CAST: Mapping[str, tuple[str, ...]] = {
    "rita": ("case_manager",),  # the requester
    "lee": ("legal_reviewer",),
    "lou": ("legal_reviewer",),
    "fin": ("finance_approver",),
    "nora": (),  # no role at all (TA-R5)
    "adm": ("admin",),
    "adm2": ("admin",),
    "sec": ("security_admin",),
    "sec2": ("security_admin",),
}


@dataclass
class Tenant:
    id: str
    ids: dict[str, str] = field(default_factory=dict)
    tokens: dict[str, str] = field(default_factory=dict)

    def email(self, name: str) -> str:
        return f"{name}@{self.id[:8]}.temporal.test"

    def __getitem__(self, name: str) -> str:
        return self.ids[name]


def seed(engine: Any, cast: Mapping[str, tuple[str, ...]] = CAST) -> Tenant:
    """A new tenant with the cast invited (not yet signed in)."""
    t = Tenant(str(uuid.uuid4()))
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO tenants (id, name) VALUES (CAST(:t AS uuid), :n)"),
            {"t": t.id, "n": f"temporal-{t.id}"},
        )
    for name, roles in cast.items():
        t.ids[name] = commands.invite(
            engine, t.id, t.email(name), roles=roles, allow_no_governing_pair=True
        )
    return t


def revision(engine: Any, user_id: str) -> int:
    with engine.connect() as conn:
        return int(
            conn.execute(
                text("SELECT auth_revision FROM users WHERE id = CAST(:u AS uuid)"), {"u": user_id}
            ).scalar_one()
        )


def status(engine: Any, user_id: str) -> str:
    with engine.connect() as conn:
        return str(
            conn.execute(
                text("SELECT status FROM users WHERE id = CAST(:u AS uuid)"), {"u": user_id}
            ).scalar_one()
        )


def roles(engine: Any, user_id: str) -> set[str]:
    with engine.connect() as conn:
        return {
            r[0]
            for r in conn.execute(
                text(
                    "SELECT r.name FROM user_roles ur JOIN roles r ON r.id = ur.role_id "
                    "WHERE ur.user_id = CAST(:u AS uuid)"
                ),
                {"u": user_id},
            )
        }


class Authority:
    """The authority changes a scenario makes, each recorded in the causal record."""

    def __init__(self, engine: Any, tenant: Tenant, record: CausalRecord) -> None:
        self.engine = engine
        self.t = tenant
        self.record = record

    # -- operator commands (person changes) ----------------------------------------------
    #
    # Each change is recorded only once the expected transition has committed: the role is
    # there (or gone), the status moved, and the person's `auth_revision` went up. A command
    # that changed nothing raises `HarnessFault`, so no scenario passes on a change that
    # never happened.

    def remove_role(self, name: str, role: str) -> int:
        return self._person(
            "remove_role",
            name,
            lambda: commands.change_roles(
                self.engine, self.t.id, self.t.email(name), add=(), remove=(role,)
            ),
            lambda: role not in roles(self.engine, self.t[name]),
            role=role,
        )

    def add_role(self, name: str, role: str) -> int:
        return self._person(
            "add_role",
            name,
            lambda: commands.change_roles(
                self.engine, self.t.id, self.t.email(name), add=(role,), remove=()
            ),
            lambda: role in roles(self.engine, self.t[name]),
            role=role,
        )

    def disable(self, name: str) -> int:
        return self._person(
            "disable",
            name,
            lambda: commands.disable(self.engine, self.t.id, self.t.email(name)),
            lambda: status(self.engine, self.t[name]) == "disabled",
        )

    def enable(self, name: str) -> int:
        return self._person(
            "enable",
            name,
            lambda: commands.enable(self.engine, self.t.id, self.t.email(name)),
            lambda: status(self.engine, self.t[name]) != "disabled",
        )

    # -- governed changes over HTTP -------------------------------------------------------

    def propose_people(
        self, app: "TemporalApp", by: str, kind: str, subject: str, **body: Any
    ) -> dict[str, Any]:
        """A governed people change, proposed over HTTP. Not recorded as a change: it changes
        nobody until applied, and the scenario records the apply it waits for."""
        r = app.post(by, "/v1/people/changes", {"kind": kind, "user_id": self.t[subject], **body})
        assert r.status_code in (201, 202), r.text
        return dict(r.json())

    def propose_settings(self, app: "TemporalApp", by: str, values: Mapping[str, Any]) -> int:
        """A settings change proposed over HTTP; returns the proposed version's number."""
        r = app.post(
            by, "/v1/settings/proposals", {"app": "contract_review", "settings": dict(values)}
        )
        assert r.status_code == 201, r.text
        return int(r.json()["proposal"]["version"])

    def settings_version(self, app: str = "contract_review") -> int | None:
        with self.engine.connect() as conn:
            found = conn.execute(
                text(
                    "SELECT version FROM tenant_settings_versions WHERE tenant_id = "
                    "CAST(:t AS uuid) AND app = :a AND state = 'active'"
                ),
                {"t": self.t.id, "a": app},
            ).scalar_one_or_none()
        return None if found is None else int(found)

    def settings_activated(self, version: int) -> int:
        """Record that a settings version became active (the scenario has seen it commit)."""
        active = self.settings_version()
        assert active == version, f"expected version {version} active, found {active}"
        self.record.append("authority.changed", change="settings", version=version)
        return version

    # -- the rules file -----------------------------------------------------------------

    def change_rules(self, base: Path, to: Path, rule: str, old: str, new: str) -> Path:
        """Write a copy of `base` with one rule's approver role changed. It takes effect when
        the next process starts, so the change is recorded when the file is written."""
        text_ = base.read_text()
        block = f"- id: {rule}\n    effect: needs_approval\n    approver_role: {old}\n"
        if text_.count(block) != 1:
            raise HarnessFault(f"rule {rule!r} with approver {old!r} not found once in {base}")
        to.write_text(
            text_.replace(block, block.replace(f"approver_role: {old}", f"approver_role: {new}"))
        )
        self.record.append(
            "authority.changed", change="rules", rule=rule, approver_role=new, file=str(to)
        )
        return to

    # -- internals ----------------------------------------------------------------------

    def _person(
        self,
        change: str,
        name: str,
        run: Callable[[], object],
        holds: Callable[[], bool],
        **data: Any,
    ) -> int:
        user = self.t[name]
        before = revision(self.engine, user)
        if holds():
            raise HarnessFault(f"{change} for {name}: already true before the change")
        run()
        after = revision(self.engine, user)
        if not holds():
            raise HarnessFault(f"{change} for {name}: the transition didn't happen")
        if after <= before:
            raise HarnessFault(f"{change} for {name}: auth_revision stayed at {before}")
        self.record.append("authority.changed", change=change, who=name, revision=after, **data)
        return after
