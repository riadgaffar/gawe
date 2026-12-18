"""The authority check at dispatch (M39 design D1).

Before each attempt of a write, the executor reads again the two people whose authority the
write stands on: the requester (the run's acting user, the proposer of a governed change) and,
when the decision needed approval, the approver of the approval that authorizes it.

- The requester holds if they are active and their original roles (`runs.roles`), their current
  roles and the tool's `required_roles` share a role. A role gained later can't stand in for
  one that was revoked. A tool with no `required_roles` checks status only.
- The approver holds if they are active and still hold the approval's `approver_role`.

Precedence: a proven requester loss, then an unreadable person, then an approver loss. A proven
loss beats an unknown, and an unknown beats a recoverable loss. Only a refusal is audited
(`authority.refused`, with the code and which person, never their roles).

People are read through a small reader: OIDC mode reads `users` and `user_roles`
(`gawe.db.authority_store`); token mode returns the token file's roles, always active. With no
reader (the memory store without sign-in, the benchmarks) there is nothing to read and no check.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from gawe.core.approvals import ApprovalRecord
from gawe.core.runs import RunRecord

REQUESTER_LOST = "requester_lost"
PROPOSER_LOST = "proposer_lost"  # the requester of a governed change is its proposer
UNREADABLE = "authority_unreadable"
APPROVER_LOST = "approver_lost"
APPROVAL_VOID = "approval_void"  # a people change has no second approval: terminal
# A requester's loss, or not knowing, ends the run; an approver's loss asks again (D4, D5).
RUN_ENDING = frozenset({REQUESTER_LOST, PROPOSER_LOST, UNREADABLE})
CODES = frozenset({*RUN_ENDING, APPROVER_LOST, APPROVAL_VOID})
GOVERNED_PROFILES = frozenset({"people", "settings"})
PEOPLE_TOOL = "gawe.people.apply"

Person = Literal["requester", "approver"]


@dataclass(frozen=True)
class Standing:
    active: bool
    roles: frozenset[str]


class AuthorityReader(Protocol):
    def standing(self, tenant_id: str, user_id: str) -> Standing | None:
        """The person's status and current roles; None if the tenant has no such person.
        Raises if they can't be read."""
        ...


class TokenAuthority:
    """Token mode: the token file's roles, always active. A user the file doesn't name is no
    one."""

    def __init__(self, roles: Mapping[tuple[str, str], frozenset[str]]) -> None:
        self._roles = dict(roles)

    def standing(self, tenant_id: str, user_id: str) -> Standing | None:
        roles = self._roles.get((tenant_id, user_id))
        return None if roles is None else Standing(True, roles)


@dataclass(frozen=True)
class AuthorityRefusal:
    code: str
    person: Person


def _requester_holds(
    standing: Standing | None, original: frozenset[str], required: frozenset[str]
) -> bool:
    if standing is None or not standing.active:
        return False
    return not required or bool(original & standing.roles & required)


def _approver_holds(standing: Standing | None, role: str) -> bool:
    return standing is not None and standing.active and role in standing.roles


class AuthorityCheck:
    def __init__(self, reader: AuthorityReader) -> None:
        self._reader = reader

    def _read(self, tenant_id: str, user_id: str | None) -> tuple[Standing | None, bool]:
        """(standing, readable)."""
        if user_id is None:
            return None, True
        try:
            return self._reader.standing(tenant_id, user_id), True
        except Exception:  # noqa: BLE001 - anything unreadable sends nothing (Q3)
            return None, False

    def refusal(
        self,
        run: RunRecord,
        *,
        tool: str,
        required_roles: frozenset[str],
        approval: ApprovalRecord | None,
    ) -> AuthorityRefusal | None:
        """None if both people hold; otherwise the refusal, by D1's precedence."""
        requester, requester_readable = self._read(run.tenant_id, run.acting_user_id)
        if requester_readable and not _requester_holds(
            requester, frozenset(run.roles), required_roles
        ):
            code = PROPOSER_LOST if run.profile in GOVERNED_PROFILES else REQUESTER_LOST
            return AuthorityRefusal(code, "requester")
        if not requester_readable:
            return AuthorityRefusal(UNREADABLE, "requester")
        if approval is None:
            return None
        approver, approver_readable = self._read(run.tenant_id, approval.decided_by)
        if not approver_readable:
            return AuthorityRefusal(UNREADABLE, "approver")
        if not _approver_holds(approver, approval.approver_role):
            return AuthorityRefusal(
                APPROVAL_VOID if tool == PEOPLE_TOOL else APPROVER_LOST, "approver"
            )
        return None
