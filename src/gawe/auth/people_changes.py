"""Governed changes to people and roles (M33 design D2-D7): the change, and the checks made when
it is proposed.

These checks are advisory. The ones that count run again inside `apply_people_change` (migration
0017), under the tenant lock; a contract test runs the cases both share through both and
compares the codes. What this module adds is what only proposal time can know: who is asking,
and what the request means for the person as they are now, so a change that would do nothing is
refused (`no_change`) instead of recorded.
"""

import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal, get_args

from gawe.auth.names import check_name

Kind = Literal["invite", "roles", "disable", "enable"]
KINDS: tuple[Kind, ...] = ("invite", "roles", "disable", "enable")
State = Literal["proposed", "applied", "rejected", "expired", "cancelled", "superseded", "refused"]
STATES: frozenset[str] = frozenset(get_args(State))

# The engine's own roles: whatever the loaded apps say, these can always be granted (D4).
ENGINE_ROLES = frozenset({"admin", "security_admin", "case_manager"})
PROPOSER_ROLE = "admin"
APPROVER_ROLE = "security_admin"

# A change's run id is derived from its id, so the run can be created after the change row that
# names it, and creating it again (recovery, a retry inside the server) finds the same run.
_RUN_NAMESPACE = uuid.UUID("0b8f7a52-3d1e-4c6a-9f21-5e7d33a0c4b9")

_ROLE_NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
MAX_EMAIL_CHARS = 320

# Codes. Those the database function also raises keep its names.
UNKNOWN_PERSON = "unknown_person"  # no such person in this tenant (another tenant's looks the same)
NOT_A_PERSON = "not_a_person"
SELF_CHANGE = "self_change"  # the proposer is the subject (D3)
UNKNOWN_ROLE = "unknown_role"
BAD_ROLE_NAME = "bad_role_name"
BAD_EMAIL = "bad_email"
BAD_NAME = "bad_name"
BAD_REQUEST = "bad_request"  # a field that doesn't belong to the kind
ALREADY_LINKED = "already_linked"
PERSON_DISABLED = "person_disabled"  # invite refused: enable them instead
ALREADY_ACTIVE = "already_active"  # invite refused: an active person's roles are changed instead
NO_CHANGE = "no_change"
NO_GOVERNING_PAIR = "no_governing_pair"
INVITE_PENDING = "invite_pending"


class PeopleChangeRefused(Exception):
    """The change can't be proposed or applied; `code` says why. Nothing was changed."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


@dataclass(frozen=True)
class Member:
    """A user as a people change sees them."""

    user_id: str
    kind: str  # person | service
    email: str | None
    display_name: str | None
    status: str  # invited | active | disabled
    linked: bool
    roles: frozenset[str]
    revision: int


@dataclass(frozen=True)
class ChangeRequest:
    """What an admin asks for. A new invite names an email; every other change names the person."""

    kind: Kind
    subject: str | None = None
    email: str | None = None
    display_name: str | None = None
    add: tuple[str, ...] = ()
    remove: tuple[str, ...] = ()


@dataclass(frozen=True)
class Proposal:
    """The request as it will be recorded: normalized against the person as they are now."""

    kind: Kind
    subject: str | None  # None: a new invite
    email: str | None
    display_name: str | None
    add: tuple[str, ...]  # sorted, each once, none already held
    remove: tuple[str, ...]  # sorted, each once, all held
    base_revision: int | None  # None: a new invite (the base is "absent")

    @property
    def needs_approval(self) -> bool:
        return needs_approval(self.kind, self.add)


@dataclass(frozen=True)
class PeopleChange:
    """A `people_changes` row."""

    id: str
    tenant_id: str
    subject: str | None
    email: str | None
    kind: Kind
    display_name: str | None
    roles_added: tuple[str, ...]
    roles_removed: tuple[str, ...]
    needs_approval: bool
    base_revision: int | None
    proposed_by: str | None
    source: str
    run_id: str | None
    approval_id: str | None
    state: State
    code: str | None
    created_at: datetime
    settled_at: datetime | None


@dataclass(frozen=True)
class Attention:
    """An open change the sweep must act on, and why."""

    change_id: str
    tenant_id: str
    created_at: datetime
    run_id: str | None
    reason: str  # orphan | ended | expired


def needs_approval(kind: str, add: Sequence[str]) -> bool:
    """D2: anything that adds (an invite, a role added, enabling someone) needs a second person,
    even when the same change also removes. Only removals and disabling apply at once."""
    return kind in ("invite", "enable") or bool(add)


def run_id_for(change_id: str) -> str:
    return str(uuid.uuid5(_RUN_NAMESPACE, str(uuid.UUID(change_id))))


def known_roles(
    approver_roles: Iterable[str | None],
    required_roles: Iterable[str] = (),
    prepare_only_roles: Iterable[str] = (),
) -> frozenset[str]:
    """D4: the roles something uses. The engine's own, every approver role in the loaded rules,
    and the roles the loaded tools require or that mark a prepared action done. A role nothing
    checks can't be granted, so a typo can't create one."""
    found = {r for r in approver_roles if r} | set(required_roles) | set(prepare_only_roles)
    return ENGINE_ROLES | frozenset(r for r in found if _ROLE_NAME.match(r))


def has_governing_pair(members: Iterable[Member]) -> bool:
    """D4: an active admin and a different active security_admin, both people. One person
    holding both roles isn't a pair: they can't approve their own proposals."""
    active = [m for m in members if m.kind == "person" and m.status == "active"]
    admins = {m.user_id for m in active if PROPOSER_ROLE in m.roles}
    approvers = {m.user_id for m in active if APPROVER_ROLE in m.roles}
    return any(a != s for a in admins for s in approvers)


def check_email(raw: str | None) -> str:
    """The operator command's rule: something with an @, no surrounding space."""
    if (
        not isinstance(raw, str)
        or "@" not in raw
        or raw != raw.strip()
        or not raw
        or len(raw) > MAX_EMAIL_CHARS
    ):
        raise PeopleChangeRefused(BAD_EMAIL, "that is not an email address")
    return raw


def _roles(names: Iterable[str]) -> tuple[str, ...]:
    out = sorted(set(names))
    for name in out:
        if not isinstance(name, str) or not _ROLE_NAME.match(name):
            raise PeopleChangeRefused(
                BAD_ROLE_NAME, "a role name is lowercase letters, digits and _"
            )
    return tuple(out)


def applied(members: Sequence[Member], proposal: Proposal) -> list[Member]:
    """The members as they would be once the proposal applies (for the pair check)."""
    if proposal.subject is None:
        return [
            *members,
            Member(
                user_id="(new)",
                kind="person",
                email=proposal.email,
                display_name=proposal.display_name,
                status="invited",
                linked=False,
                roles=frozenset(proposal.add),
                revision=0,
            ),
        ]
    out = []
    for m in members:
        if m.user_id == proposal.subject:
            status = m.status
            if proposal.kind == "disable":
                status = "disabled"
            elif proposal.kind == "enable":
                status = "active" if m.linked else "invited"
            m = replace(
                m, status=status, roles=(m.roles | set(proposal.add)) - set(proposal.remove)
            )
        out.append(m)
    return out


def propose(
    request: ChangeRequest,
    *,
    proposer: str | None,
    members: Sequence[Member],
    grantable: Iterable[str],
) -> Proposal:
    """Checks a request against the tenant as it is now and returns what to record, or raises
    `PeopleChangeRefused`. `proposer` is None for an operator command."""
    if request.kind not in KINDS:
        raise PeopleChangeRefused(BAD_REQUEST, "unknown kind of change")
    add, remove = _roles(request.add), _roles(request.remove)
    if set(add) & set(remove):
        raise PeopleChangeRefused(BAD_REQUEST, "a role can't be both added and removed")
    if request.kind != "invite" and (request.email is not None or request.display_name is not None):
        raise PeopleChangeRefused(BAD_REQUEST, "only an invite carries an email or a name")
    if request.kind == "invite" and remove:
        raise PeopleChangeRefused(BAD_REQUEST, "an invite only adds roles")
    if request.kind in ("disable", "enable") and (add or remove):
        raise PeopleChangeRefused(BAD_REQUEST, "disable and enable carry no roles")
    if request.kind == "roles" and not (add or remove):
        raise PeopleChangeRefused(NO_CHANGE, "nothing to add or remove")

    name = None
    if request.display_name is not None:
        checked = check_name(request.display_name)
        if checked.name is None:
            raise PeopleChangeRefused(BAD_NAME, f"that name can't be used ({checked.problem})")
        name = checked.name

    by_id = {m.user_id: m for m in members}
    person: Member | None
    if request.kind == "invite":
        email = check_email(request.email)
        if request.subject is not None:
            raise PeopleChangeRefused(BAD_REQUEST, "an invite names an email, not a person")
        person = next(
            (m for m in members if m.email is not None and m.email.lower() == email.lower()), None
        )
        if person is not None:
            if person.linked:
                raise PeopleChangeRefused(ALREADY_LINKED, "that person has already signed in")
            if person.status == "disabled":
                raise PeopleChangeRefused(PERSON_DISABLED, "that person is disabled; enable them")
            if person.status == "active":
                raise PeopleChangeRefused(
                    ALREADY_ACTIVE, "that person is active; change their roles"
                )
            email = person.email or email
    else:
        email = None
        person = by_id.get(request.subject or "")
        if person is None:
            raise PeopleChangeRefused(UNKNOWN_PERSON, "no such person")
    if person is not None and person.kind != "person":
        raise PeopleChangeRefused(NOT_A_PERSON, "only people are changed here")
    if person is not None and proposer is not None and person.user_id == proposer:
        raise PeopleChangeRefused(SELF_CHANGE, "nobody proposes a change to themselves")

    unknown = sorted(set(add) - set(grantable))
    if unknown:
        raise PeopleChangeRefused(UNKNOWN_ROLE, f"nothing uses the role {unknown[0]!r}")

    # Drop what is already so; refuse a change with nothing left (plan S3).
    held = person.roles if person is not None else frozenset()
    add = tuple(r for r in add if r not in held)
    remove = tuple(r for r in remove if r in held)
    if person is not None:
        if request.kind == "invite" and not add and (name is None or name == person.display_name):
            raise PeopleChangeRefused(NO_CHANGE, "already invited, with those roles")
        if request.kind == "roles" and not (add or remove):
            raise PeopleChangeRefused(NO_CHANGE, "the person already has exactly that")
        if request.kind == "disable" and person.status == "disabled":
            raise PeopleChangeRefused(NO_CHANGE, "already disabled")
        if request.kind == "enable" and person.status != "disabled":
            raise PeopleChangeRefused(NO_CHANGE, "not disabled")

    proposal = Proposal(
        kind=request.kind,
        subject=person.user_id if person is not None else None,
        email=email,
        display_name=name,
        add=add,
        remove=remove,
        base_revision=person.revision if person is not None else None,
    )
    if not has_governing_pair(applied(members, proposal)):
        raise PeopleChangeRefused(
            NO_GOVERNING_PAIR,
            "the tenant must keep an active admin and a different active security_admin",
        )
    return proposal


def from_row(row: Mapping[Any, Any]) -> PeopleChange:
    def s(key: str) -> str | None:
        value = row[key]
        return None if value is None else str(value)

    return PeopleChange(
        id=str(row["id"]),
        tenant_id=str(row["tenant_id"]),
        subject=s("subject"),
        email=s("email"),
        kind=row["kind"],
        display_name=s("display_name"),
        roles_added=tuple(row["roles_added"] or ()),
        roles_removed=tuple(row["roles_removed"] or ()),
        needs_approval=bool(row["needs_approval"]),
        base_revision=None if row["base_revision"] is None else int(row["base_revision"]),
        proposed_by=s("proposed_by"),
        source=str(row["source"]),
        run_id=s("run_id"),
        approval_id=s("approval_id"),
        state=row["state"],
        code=s("code"),
        created_at=row["created_at"],
        settled_at=row["settled_at"],
    )
